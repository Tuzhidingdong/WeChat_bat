"""Fail-closed native WeChat album selection for already-saved multi-article drafts.

The module deliberately automates only the authenticated editor UI. It does not
invent or call undocumented album-assignment endpoints and never publishes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qs

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from .common import ROOT, read_json
    from .collections import resolve_collection
    from .delivery_safety import DraftDeliveryLedger
    from .wechat_api import load_account
except ImportError:
    from scripts.common import ROOT, read_json
    from scripts.collections import resolve_collection
    from scripts.delivery_safety import DraftDeliveryLedger
    from scripts.wechat_api import load_account


class NativeCollectionAssignmentError(RuntimeError):
    """The editor did not expose an unambiguous, verifiable collection action."""


def normalize_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


_TAIL_COLLECTION_RE = re.compile(r"查看「([^」]+)」合集")


def extract_tail_collection_name(text: str | None) -> str | None:
    """Extract the unique collection name from the article's tail link, or None if missing/ambiguous."""
    if not text:
        return None
    matches = {normalize_text(m.group(1)) for m in _TAIL_COLLECTION_RE.finditer(text) if normalize_text(m.group(1))}
    if len(matches) == 1:
        return next(iter(matches))
    return None


def decide_collection_action(target_name: str | None, current_name: str | None) -> str:
    """Decide whether to ALREADY_ASSIGNED, ASSIGN, CORRECT, or SKIPPED_NO_EXACT_TARGET."""
    target = normalize_text(target_name)
    if not target:
        return "SKIPPED_NO_EXACT_TARGET"
    current = normalize_text(current_name)
    if current == target:
        return "ALREADY_ASSIGNED"
    if not current or current in {"未添加", "无", "未选择"}:
        return "ASSIGN"
    return "CORRECT"


def album_id_from_url(value: str) -> str:
    parts = urlsplit(value or "")
    if parts.scheme != "https" or parts.hostname != "mp.weixin.qq.com" or parts.path != "/mp/appmsgalbum":
        raise NativeCollectionAssignmentError("Configured collection URL is not a WeChat public album URL.")
    query = parse_qs(parts.query)
    album_ids = query.get("album_id", [])
    if len(album_ids) != 1 or not album_ids[0].strip():
        raise NativeCollectionAssignmentError("Configured collection URL must contain exactly one album_id.")
    return album_ids[0].strip()


def _read_session_token(page) -> str:
    """Read a current session token from the official page URL or its links."""
    value = page.evaluate("""() => {
      const current = new URL(location.href).searchParams.get("token");
      if (current && /^\\d+$/.test(current)) return current;
      for (const link of document.querySelectorAll('a[href*="token="]')) {
        try {
          const target = new URL(link.href, location.href);
          const token = target.searchParams.get("token");
          if (target.origin === location.origin && token && /^\\d+$/.test(token)) return token;
        } catch (_) {}
      }
      return "";
    }""")
    return str(value or "").strip()


def build_editor_url(appmsgid: str, token: str) -> str:
    if not str(appmsgid).isdigit() or not str(token).isdigit():
        raise NativeCollectionAssignmentError("A numeric saved appmsgid and current numeric session token are required.")
    query = urlencode({
        "t": "media/appmsg_edit",
        "action": "edit",
        "type": "77",
        "appmsgid": str(appmsgid),
        "isMul": "1",
        "replaceScene": "0",
        "isSend": "0",
        "isFreePublish": "0",
        "token": str(token),
        "lang": "zh_CN",
    })
    return "https://mp.weixin.qq.com/cgi-bin/appmsg?" + query


def build_collection_targets(account_key: str, articles: list[dict]) -> list[dict]:
    targets: list[dict] = []
    for index, article in enumerate(articles, 1):
        title = normalize_text(article.get("title"))
        pillar_id = normalize_text(article.get("pillar_id"))
        if not title or not pillar_id:
            raise NativeCollectionAssignmentError(f"Article {index} has no exact title or pillar_id.")
        _, _, collection = resolve_collection(account_key, pillar_id)
        if collection.get("native_assign_enabled") is False:
            continue
        album_id = collection.get("album_id") or album_id_from_url(collection.get("url", ""))
        targets.append({
            "slot": index,
            "title": title,
            "pillar_id": pillar_id,
            "collection_name": normalize_text(collection.get("name")),
            "collection_url": collection["url"],
            "album_id": album_id,
        })
    return targets


def _one_visible(page, selector: str, label: str):
    if not isinstance(selector, str) or not selector.strip():
        raise NativeCollectionAssignmentError(f"Local browser config is missing selectors.{label}.")
    locator = page.locator(selector)
    count = locator.count()
    if count != 1:
        raise NativeCollectionAssignmentError(
            f"selectors.{label} must match exactly one element; matched={count}."
        )
    if not locator.is_visible() or not locator.is_enabled():
        raise NativeCollectionAssignmentError(f"selectors.{label} is not visible and enabled.")
    return locator


def _read_locator(locator) -> str:
    return normalize_text(locator.evaluate(
        "(el) => ((el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') ? el.value : (el.innerText || el.textContent || ''))"
    ))


def _dismiss_education_dialog(page) -> bool:
    """Best-effort dismiss WeChat's floating `.education-dialog` overlay if visible."""
    try:
        dismissed = bool(page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const wrappers = [...document.querySelectorAll(
                ".education-dialog, .weui-desktop-dialog__wrp.education-dialog"
              )].filter((el) => isVisible(el));
              if (wrappers.length === 0) return false;
              const dlg = wrappers[0];
              const closeBtn = dlg.querySelector(
                ".weui-desktop-dialog__close-btn, [aria-label='关闭'], .close, .icon_close"
              );
              if (closeBtn && isVisible(closeBtn)) {
                closeBtn.click();
                return true;
              }
              const labels = new Set(["知道了", "我知道了", "跳过", "关闭", "取消", "确定", "立即体验"]);
              const btns = [...dlg.querySelectorAll("button, a, span")].filter((el) => {
                if (!isVisible(el)) return false;
                return labels.has(norm(el.innerText || el.textContent));
              });
              btns.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              if (btns.length > 0) {
                btns[0].click();
                return true;
              }
              return false;
            }"""
        ))
        if dismissed:
            page.wait_for_timeout(400)
        return dismissed
    except Exception:
        return False


def _goto_editor(page, editor_url: str) -> None:
    """Navigate to the draft editor with one retry for transient HTTP/2 resets."""
    for attempt in range(2):
        try:
            page.goto(editor_url, wait_until="domcontentloaded", timeout=45000)
            return
        except Exception as exc:
            msg = str(exc)
            transient = any(tok in msg for tok in ("ERR_HTTP2_PROTOCOL_ERROR", "ERR_CONNECTION_RESET", "ERR_NETWORK_CHANGED"))
            if attempt == 0 and transient:
                page.wait_for_timeout(1500)
                continue
            raise


def _current_article(page, selectors: dict, target: dict) -> None:
    item_selector = selectors.get("collection_article_item", "")
    if not item_selector:
        raise NativeCollectionAssignmentError(
            "Local browser config is missing selectors.collection_article_item."
        )
    matches = page.locator(item_selector).filter(has_text=target["title"])
    count = matches.count()
    if count != 1:
        raise NativeCollectionAssignmentError(
            f"Article navigation for slot {target['slot']} must match exactly one row; matched={count}."
        )
    if not matches.is_visible() or not matches.is_enabled():
        raise NativeCollectionAssignmentError(f"Article navigation is not visible for slot {target['slot']}.")
    _dismiss_education_dialog(page)
    try:
        matches.click(timeout=8000)
    except Exception as exc:
        if "education-dialog" in str(exc) and _dismiss_education_dialog(page):
            matches.click(timeout=8000)
        else:
            raise
    title_selector = selectors.get("title", "")
    page.locator(title_selector).wait_for(state="visible", timeout=10000)
    _one_visible(page, title_selector, "title")
    page.wait_for_function(
        r"""({selector, expected}) => {
          const nodes = [...document.querySelectorAll(selector)];
          if (nodes.length !== 1) return false;
          const el = nodes[0];
          const value = ("value" in el ? el.value : (el.innerText || el.textContent || ""));
          return String(value).replace(/\s+/g, " ").trim() === expected;
        }""",
        arg={"selector": title_selector, "expected": target["title"]},
        timeout=10000,
    )
    title = _read_locator(_one_visible(page, title_selector, "title"))
    if title != target["title"]:
        raise NativeCollectionAssignmentError(
            f"Article switch mismatch: expected {target['title']!r}, editor shows {title!r}."
        )


def _read_selected_collection(page, selectors: dict) -> str:
    locator = _one_visible(page, selectors.get("collection_selected", ""), "collection_selected")
    return _read_locator(locator)


def _find_visible_collection_matches(
    page,
    option_selector: str,
    expected: str,
    *,
    timeout_ms: int = 6000,
) -> list:
    """Poll for visible option elements matching expected text until a unique match settles or timeout."""
    deadline = time.monotonic() + max(0.2, timeout_ms / 1000.0)
    last_matches: list = []
    while True:
        candidates = page.locator(option_selector).filter(has_text=expected)
        exact_matches = [
            candidate
            for candidate in candidates.all()
            if candidate.is_visible() and normalize_text(_read_locator(candidate)) == expected
        ]
        last_matches = exact_matches
        if len(exact_matches) == 1:
            return exact_matches
        if time.monotonic() >= deadline:
            return last_matches
        page.wait_for_timeout(150)


def _select_one_collection(page, selectors: dict, target: dict, unassigned_text: str) -> None:
    selected = _read_selected_collection(page, selectors)
    expected = target["collection_name"]
    if selected == expected:
        return
    if selected != unassigned_text:
        raise NativeCollectionAssignmentError(
            f"Slot {target['slot']} already has a different or ambiguous collection value {selected!r}; "
            "the automation will not replace it."
        )

    open_selector = selectors.get("collection_open", "")
    search_selector = selectors.get("collection_search", "")
    if not search_selector:
        raise NativeCollectionAssignmentError("Local browser config is missing selectors.collection_search.")
    option_selector = selectors.get("collection_option", "")
    if not option_selector:
        raise NativeCollectionAssignmentError("Local browser config is missing selectors.collection_option.")

    _one_visible(page, open_selector, "collection_open").click(timeout=8000)
    page.locator(search_selector).wait_for(state="visible", timeout=10000)
    search = _one_visible(page, search_selector, "collection_search")
    search.fill(expected, timeout=8000)

    exact_matches = _find_visible_collection_matches(page, option_selector, expected, timeout_ms=6000)
    if len(exact_matches) != 1:
        # WeChat's Vue dropdown occasionally leaves options hidden or transiently unfiltered
        # after a fast fill; re-trigger input or re-open the picker once before failing closed.
        if search.is_visible():
            search.click(timeout=3000)
            search.fill("", timeout=3000)
            if hasattr(search, "type"):
                search.type(expected, delay=25)
            else:
                search.fill(expected, timeout=8000)
        else:
            _one_visible(page, open_selector, "collection_open").click(timeout=8000)
            page.locator(search_selector).wait_for(state="visible", timeout=10000)
            search = _one_visible(page, search_selector, "collection_search")
            search.fill(expected, timeout=8000)
        exact_matches = _find_visible_collection_matches(page, option_selector, expected, timeout_ms=6000)

    if not exact_matches:
        raise NativeCollectionAssignmentError(
            f"Collection option {expected!r} must match at least one visible result; matched=0."
        )
    # WeChat's Vue dropdown occasionally renders duplicate/nested visible nodes with
    # the exact same collection label (matched=2). Click the first exact match and
    # rely on the strict post-confirm read-back check below to confirm selection.
    exact_matches[0].click(timeout=8000)
    confirm_selector = selectors.get("collection_confirm", "")
    if not confirm_selector:
        raise NativeCollectionAssignmentError("Local browser config is missing selectors.collection_confirm.")
    page.locator(confirm_selector).wait_for(state="visible", timeout=10000)
    _one_visible(page, confirm_selector, "collection_confirm").click(timeout=8000)
    selected_selector = selectors.get("collection_selected", "")
    if not selected_selector:
        raise NativeCollectionAssignmentError("Local browser config is missing selectors.collection_selected.")
    page.wait_for_function(
        """({selector, expected}) => {
          const nodes = [...document.querySelectorAll(selector)];
          if (nodes.length !== 1) return false;
          const el = nodes[0];
          const value = ("value" in el ? el.value : (el.innerText || el.textContent || ""));
          return String(value).replace(/\\s+/g, " ").trim() === expected;
        }""",
        arg={"selector": selected_selector, "expected": expected},
        timeout=10000,
    )
    observed = _read_selected_collection(page, selectors)
    if observed != expected:
        raise NativeCollectionAssignmentError(
            f"Collection selector read-back mismatch for slot {target['slot']}: "
            f"expected {expected!r}, observed {observed!r}."
        )


def _read_original_status(page) -> str:
    """Read the current article's WeChat original-declaration status ('DECLARED', 'UNDECLARED', or 'UNAVAILABLE')."""
    try:
        status = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              // Find the '原创' setting row in the WeChat draft editor
              const rows = [...document.querySelectorAll(
                ".original_area, .js_original_area, #js_original, .setting-group__item, .weui-desktop-form__control-group, .appmsg_setting_item, div, section, li"
              )];
              for (const row of rows) {
                if (!isVisible(row)) continue;
                const txt = norm(row.innerText || row.textContent);
                if (!txt || txt.length > 160) continue;
                if (!txt.includes("原创")) continue;
                if (txt.includes("赞赏") && txt.includes("声明原创后才可开启") && !txt.includes("未声明") && !txt.includes("文字原创")) continue;
                if (txt.includes("文字原创") || txt.includes("已声明")) return "DECLARED";
                if (txt.includes("未声明")) return "UNDECLARED";
              }
              return "UNAVAILABLE";
            }"""
        )
        return str(status or "UNAVAILABLE")
    except Exception:
        return "UNAVAILABLE"


def _declare_original_on_current_article(page, target: dict) -> str:
    """Declare '文字原创' on the currently selected article (Slots 2-4 only; Slot 1 is never declared).

    Follows the live WeChat draft editor flow:
    1. Click '未声明' in the '原创' setting row;
    2. Ensure '文字原创' radio is selected;
    3. Check '我已阅读并同意《微信公众平台原创声明及相关功能使用协议》';
    4. Click '确定' and verify the row updates from '未声明' to '文字原创'/'已声明'.
    Non-blocking: if the UI is unavailable, returns a diagnostic status without failing draft/collection save.
    """
    slot = int(target.get("slot") or 0)
    if slot <= 1:
        return "SKIPPED_SLOT1"

    current = _read_original_status(page)
    if current == "DECLARED":
        return "ALREADY_DECLARED"
    if current != "UNDECLARED":
        return "UNAVAILABLE"

    try:
        # Click the '未声明' trigger inside the visible '原创' row
        clicked = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const candidates = [...document.querySelectorAll("a, span, div, button")].filter((el) => {
                if (!isVisible(el)) return false;
                const t = norm(el.innerText || el.textContent);
                return t === "未声明" || t === "未声明 >" || t === "未声明>";
              });
              // Pick the deepest visible '未声明' element (avoid clicking a giant outer container)
              candidates.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              if (candidates.length > 0) {
                candidates[0].scrollIntoView({ block: "center" });
                candidates[0].click();
                return true;
              }
              return false;
            }"""
        )
        if not clicked:
            return "TRIGGER_NOT_FOUND"

        # Wait for the '原创' modal dialog containing '声明类型' / '我已阅读并同意'
        page.wait_for_function(
            """() => {
              const txt = document.body?.innerText || "";
              return txt.includes("声明类型") && txt.includes("我已阅读并同意");
            }""",
            timeout=8000,
        )
        page.wait_for_timeout(300)

        # In the modal: ensure '文字原创' is selected, check the agreement box, and click '确定'
        modal_result = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              // Locate the visible modal dialog containing '我已阅读并同意'
              const dialogs = [...document.querySelectorAll(
                ".weui-desktop-dialog, .original_dialog, [role='dialog'], .dialog_wrp, div"
              )].filter((el) => {
                if (!isVisible(el)) return false;
                const t = norm(el.innerText || el.textContent);
                return t.includes("声明类型") && t.includes("我已阅读并同意") && t.includes("确定");
              });
              dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              const dlg = dialogs[0];
              if (!dlg) return "DIALOG_NOT_FOUND";

              // 1. Ensure '文字原创' radio is selected
              const textOrigLabels = [...dlg.querySelectorAll("label, span, div")].filter((el) => {
                if (!isVisible(el)) return false;
                return norm(el.innerText || el.textContent) === "文字原创";
              });
              if (textOrigLabels.length > 0) {
                const input = textOrigLabels[0].closest("label")?.querySelector("input[type='radio']");
                if (!input || !input.checked) {
                  textOrigLabels[0].click();
                }
              }

              // 2. Check the agreement checkbox ('我已阅读并同意...')
              let checkedAgreement = false;
              const checkboxes = [...dlg.querySelectorAll("input[type='checkbox']")];
              for (const cb of checkboxes) {
                const parentTxt = norm((cb.closest("label") || cb.parentElement)?.innerText || "");
                if (parentTxt.includes("我已阅读并同意") || checkboxes.length === 1) {
                  if (!cb.checked) {
                    const lbl = cb.closest("label");
                    if (lbl && isVisible(lbl)) lbl.click();
                    else cb.click();
                  }
                  checkedAgreement = true;
                  break;
                }
              }
              if (!checkedAgreement) {
                const agreeLabels = [...dlg.querySelectorAll("label, i, span")].filter((el) => {
                  if (!isVisible(el)) return false;
                  const t = norm(el.innerText || el.textContent);
                  return t.includes("我已阅读并同意");
                });
                if (agreeLabels.length > 0) {
                  agreeLabels[0].click();
                  checkedAgreement = true;
                }
              }
              if (!checkedAgreement) return "AGREEMENT_CHECKBOX_NOT_FOUND";
              return "READY_TO_CONFIRM";
            }"""
        )
        if modal_result != "READY_TO_CONFIRM":
            return str(modal_result)

        page.wait_for_timeout(250)
        # 3. Click the visible '确定' button inside the original-declaration dialog
        confirmed = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const dialogs = [...document.querySelectorAll(
                ".weui-desktop-dialog, .original_dialog, [role='dialog'], .dialog_wrp, div"
              )].filter((el) => {
                if (!isVisible(el)) return false;
                const t = norm(el.innerText || el.textContent);
                return t.includes("声明类型") && t.includes("我已阅读并同意") && t.includes("确定");
              });
              dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              const dlg = dialogs[0];
              if (!dlg) return false;
              const btns = [...dlg.querySelectorAll("button, a")].filter((el) => {
                if (!isVisible(el)) return false;
                return norm(el.innerText || el.textContent) === "确定";
              });
              if (btns.length > 0) {
                btns[0].click();
                return true;
              }
              return false;
            }"""
        )
        if not confirmed:
            return "CONFIRM_BUTTON_NOT_FOUND"

        page.wait_for_timeout(800)
        after = _read_original_status(page)
        return "DECLARED_TEXT_ORIGINAL" if after == "DECLARED" else f"POST_CONFIRM_{after}"
    except Exception as exc:
        print(f"  [OriginalDeclare] Warning on slot {slot}: {exc}")
        return f"ERROR:{type(exc).__name__}"


IN_ARTICLE_AD_ACCOUNTS: frozenset[str] = frozenset({"research_subscription"})
IN_ARTICLE_AD_PREFERRED_CATEGORIES: tuple[str, ...] = (
    "教育",
    "通讯和IT服务",
    "游戏",
    "数字传媒内容",
    "图书音像",
)
IN_ARTICLE_AD_SIMILAR_CATEGORIES: tuple[str, ...] = (
    "软件工具",
    "数字媒体平台",
    "文娱用品",
    "电器数码",
    "教育培训",
    "职业教育",
    "文化娱乐",
    "阅读",
    "出版",
    "科技",
    "互联网",
    "IT服务",
    "通讯",
    "传媒",
    "影视",
    "游戏电竞",
)
IN_ARTICLE_AD_SIMILAR_KEYWORDS: tuple[str, ...] = (
    "教育", "培训", "学术", "科研", "留学", "考试",
    "通讯", "IT", "软件", "科技", "数码", "互联网", "云计算", "人工智能", "电子",
    "游戏", "电竞", "动漫",
    "传媒", "媒体", "文娱", "文化", "娱乐", "影视", "音乐", "视频",
    "图书", "音像", "阅读", "出版", "书籍",
)


def _choose_ad_categories(
    available_labels: list[str],
    *,
    preferred: tuple[str, ...] = IN_ARTICLE_AD_PREFERRED_CATEGORIES,
    similar: tuple[str, ...] = IN_ARTICLE_AD_SIMILAR_CATEGORIES,
    keywords: tuple[str, ...] = IN_ARTICLE_AD_SIMILAR_KEYWORDS,
) -> list[str]:
    """Select preferred ad categories first, then fill missing slots with similar ones."""
    seen_avail: set[str] = set()
    clean: list[str] = []
    for raw in available_labels or []:
        label = str(raw or "").strip()
        if not label or label == "全部类目" or label in seen_avail:
            continue
        seen_avail.add(label)
        clean.append(label)
    if not clean:
        return []

    target_count = len(preferred)
    chosen: list[str] = []
    chosen_set: set[str] = set()

    # 1. Exact matches against preferred list (in preferred order)
    avail_set = set(clean)
    for pref in preferred:
        if pref in avail_set and pref not in chosen_set:
            chosen.append(pref)
            chosen_set.add(pref)

    # 2. Exact matches against similar fallback list (only if some preferred were missing)
    if len(chosen) < target_count:
        for sim in similar:
            if sim in avail_set and sim not in chosen_set:
                chosen.append(sim)
                chosen_set.add(sim)
                if len(chosen) >= target_count:
                    break

    # 3. Substring keyword fallback (handles WeChat taxonomy renames)
    if len(chosen) < target_count:
        lower_keywords = [kw.lower() for kw in keywords]
        for label in clean:
            if label in chosen_set:
                continue
            low = label.lower()
            if any(kw in low for kw in lower_keywords):
                chosen.append(label)
                chosen_set.add(label)
                if len(chosen) >= target_count:
                    break

    return chosen


def _read_in_article_ad_status(page) -> str:
    """Read the current article's mid-article ad status ('ENABLED', 'DISABLED', or 'UNAVAILABLE')."""
    try:
        status = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const classify = (txt) => {
                if (txt.includes("不开启文中广告") || txt.includes("不展示文中广告") || txt.includes("未开启文中广告")) {
                  return "DISABLED";
                }
                if (
                  txt.includes("智能插入")
                  || txt.includes("手动插入")
                  || txt.includes("开启文中广告")
                  || txt.includes("展示文中广告")
                ) {
                  return "ENABLED";
                }
                return null;
              };
              // 1. Confirmed WeChat editor ad status element
              const direct = [...document.querySelectorAll(".auto_insert_count_tips, .js_insert_ad_allow_click")];
              for (const el of direct) {
                if (!isVisible(el)) continue;
                const txt = norm(el.innerText || el.textContent);
                const hit = classify(txt);
                if (hit) return hit;
              }
              // 2. Fallback: generic setting row containing '广告'
              const rows = [...document.querySelectorAll(
                ".setting-group__item, .setting-group__checkbox-item, .weui-desktop-form__control-group, .appmsg_setting_item, div, section, li"
              )];
              const matches = [];
              for (const row of rows) {
                if (!isVisible(row)) continue;
                const txt = norm(row.innerText || row.textContent);
                if (!txt || txt.length > 220) continue;
                if (!txt.includes("广告")) continue;
                if (txt.includes("程序化广告") && txt.includes("插入方式")) continue;
                if (!(txt.includes("文中广告") || txt.includes("智能插入") || txt.includes("手动插入") || txt.includes("关键词广告") || txt.includes("留言区广告"))) continue;
                matches.push({ el: row, txt });
              }
              matches.sort((a, b) => a.el.querySelectorAll("*").length - b.el.querySelectorAll("*").length);
              for (const item of matches) {
                const hit = classify(item.txt);
                if (hit) return hit;
              }
              return "UNAVAILABLE";
            }"""
        )
        return str(status or "UNAVAILABLE")
    except Exception:
        return "UNAVAILABLE"


def _find_ad_dialog_context(page, timeout_ms: int = 8000):
    """Locate the Playwright page or child iframe hosting the '程序化广告' form body."""
    check_js = """() => {
      const txt = String(document.body?.innerText || "");
      return txt.includes("智能插入") || (txt.includes("插入方式") && txt.includes("商品类目"));
    }"""
    main_frame = getattr(page, "main_frame", None)
    steps = max(1, int(timeout_ms) // 250)
    for _ in range(steps):
        # 1. Check main page (only if a visible dialog contains the controls, avoiding unrelated body text)
        try:
            in_main = bool(page.evaluate(
                """() => {
                  const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
                  const isVisible = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  };
                  return [...document.querySelectorAll(".weui-desktop-dialog, [role='dialog'], .dialog_wrp")].some((el) => {
                    if (!isVisible(el)) return false;
                    const t = norm(el.innerText || el.textContent);
                    return t.includes("智能插入") || (t.includes("插入方式") && t.includes("商品类目"));
                  });
                }"""
            ))
            if in_main:
                return page, False
        except Exception:
            pass
        # 2. Check all child iframes (WeChat embeds '程序化广告' body inside an iframe)
        for frame in list(getattr(page, "frames", []) or []):
            if frame is main_frame:
                continue
            try:
                if hasattr(frame, "is_detached") and frame.is_detached():
                    continue
                if bool(frame.evaluate(check_js)):
                    return frame, True
            except Exception:
                continue
        page.wait_for_timeout(250)
    return None, False


def _close_ad_dialog_if_open(page) -> None:
    """Best-effort close any still-open ad/modal dialog so it never blocks later UI actions."""
    try:
        closed = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const dialogs = [...document.querySelectorAll(
                ".weui-desktop-dialog, [role='dialog'], .dialog_wrp"
              )].filter((el) => isVisible(el));
              // Prefer dialogs mentioning ad/traffic-master first; otherwise close the last visible dialog.
              dialogs.sort((a, b) => {
                const ta = norm(a.innerText || a.textContent);
                const tb = norm(b.innerText || b.textContent);
                const sa = (ta.includes("程序化广告") || ta.includes("文中广告") || ta.includes("流量主") || ta.includes("广告")) ? 0 : 1;
                const sb = (tb.includes("程序化广告") || tb.includes("文中广告") || tb.includes("流量主") || tb.includes("广告")) ? 0 : 1;
                if (sa !== sb) return sa - sb;
                return a.querySelectorAll("*").length - b.querySelectorAll("*").length;
              });
              const dlg = dialogs[0];
              if (!dlg) return false;
              const cancelBtn = [...dlg.querySelectorAll("button, a")].find((el) => {
                if (!isVisible(el)) return false;
                const t = norm(el.innerText || el.textContent);
                return t === "取消" || t === "我知道了" || t === "知道了" || t === "关闭";
              });
              if (cancelBtn) { cancelBtn.click(); return true; }
              const closeBtn = dlg.querySelector(".weui-desktop-dialog__close-btn, [aria-label='关闭'], .close");
              if (closeBtn && isVisible(closeBtn)) { closeBtn.click(); return true; }
              return false;
            }"""
        )
        if closed:
            page.wait_for_timeout(350)
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
        except Exception:
            pass
    except Exception:
        pass


def _configure_in_article_ad_on_current_article(page, account_key: str, target: dict) -> dict[str, Any]:
    """Enable smart-insert mid-article ad ('文中广告 -> 智能插入') for eligible accounts.

    Strictly non-blocking: any missing UI element, renamed category, or unexpected error
    is logged and returned as a diagnostic status without ever blocking draft or collection save.
    """
    acct = str(account_key or "").strip().lower()
    if acct not in IN_ARTICLE_AD_ACCOUNTS:
        return {"status": "SKIPPED_ACCOUNT", "selected_categories": []}

    slot = int(target.get("slot") or 0)
    current = _read_in_article_ad_status(page)
    if current == "ENABLED":
        print(f"  [InArticleAd] Slot {slot}: ALREADY_ENABLED (no change)")
        return {"status": "ALREADY_ENABLED", "selected_categories": []}
    if current != "DISABLED":
        print(f"  [InArticleAd] Slot {slot}: UNAVAILABLE (status={current})")
        return {"status": "UNAVAILABLE", "selected_categories": []}

    dialog_opened = False
    try:
        clicked = page.evaluate(
            """() => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const candidates = [...document.querySelectorAll("a, span, div, button")].filter((el) => {
                if (!isVisible(el)) return false;
                const t = norm(el.innerText || el.textContent);
                if (!t || t.length > 120) return false;
                return t.includes("不开启文中广告") || t.includes("不展示文中广告") || t.includes("未开启文中广告");
              });
              candidates.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              if (candidates.length > 0) {
                candidates[0].scrollIntoView({ block: "center" });
                candidates[0].click();
                return true;
              }
              return false;
            }"""
        )
        if not clicked:
            return {"status": "TRIGGER_NOT_FOUND", "selected_categories": []}

        # Mark dialog as potentially opened immediately after clicking so `finally`
        # always cleans up any overlay/modal even if locating the dialog/iframe times out.
        dialog_opened = True

        # Wait for the '程序化广告' form body either inline in the dialog or inside a child iframe.
        target_ctx, is_iframe = _find_ad_dialog_context(page, timeout_ms=8000)
        if target_ctx is None:
            frame_urls = [str(getattr(f, "url", ""))[:120] for f in list(getattr(page, "frames", []) or []) if f is not getattr(page, "main_frame", None)][:5]
            dlg_html = ""
            try:
                dlg_html = str(page.evaluate(
                    """() => {
                      const d = [...document.querySelectorAll(".weui-desktop-dialog, [role='dialog']")].find((el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && (el.innerText || "").includes("程序化广告");
                      });
                      return d ? String(d.innerHTML || "").replace(/\\s+/g, " ").slice(0, 200) : "none";
                    }"""
                ) or "")
            except Exception:
                pass
            print(f"  [InArticleAd] Slot {slot}: DIALOG_NOT_FOUND | frames={frame_urls} | html={dlg_html}")
            return {"status": "DIALOG_NOT_FOUND", "selected_categories": []}

        page.wait_for_timeout(300)

        # Ensure '智能插入' radio is selected
        radio_state = target_ctx.evaluate(
            """(isIframe) => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              let dlg = null;
              if (isIframe) {
                dlg = document.body;
              } else {
                const dialogs = [...document.querySelectorAll(
                  ".weui-desktop-dialog, [role='dialog'], .dialog_wrp, div"
                )].filter((el) => {
                  if (!isVisible(el)) return false;
                  const t = norm(el.innerText || el.textContent);
                  return t.includes("智能插入") || (t.includes("插入方式") && t.includes("商品类目"));
                });
                dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
                dlg = dialogs[0] || null;
              }
              if (!dlg) return "DIALOG_NOT_FOUND";

              // Ensure '文中广告' tab is clicked if present and not already showing '智能插入'
              const smartLabels = [...dlg.querySelectorAll("label, span, div")].filter((el) => {
                if (!isVisible(el)) return false;
                return norm(el.innerText || el.textContent) === "智能插入";
              });
              smartLabels.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
              if (smartLabels.length === 0) return "SMART_INSERT_NOT_FOUND";
              const radio = smartLabels[0].closest("label")?.querySelector("input[type='radio']");
              if (!radio || !radio.checked) {
                (smartLabels[0].closest("label") || smartLabels[0]).click();
              }
              return "OK";
            }""",
            arg=is_iframe,
        )
        if radio_state != "OK":
            print(f"  [InArticleAd] Slot {slot}: {radio_state}")
            return {"status": str(radio_state), "selected_categories": []}

        page.wait_for_timeout(300)

        # Read available category chips and their current selection state
        chips = target_ctx.evaluate(
            """(isIframe) => {
              const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const isGreen = (colorStr) => {
                const m = String(colorStr || "").match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/i);
                if (!m) return false;
                const r = Number(m[1]), g = Number(m[2]), b = Number(m[3]);
                return g > 130 && g > r + 40 && g > b + 20;
              };
              let dlg = null;
              if (isIframe) {
                dlg = document.body;
              } else {
                const dialogs = [...document.querySelectorAll(
                  ".weui-desktop-dialog, [role='dialog'], .dialog_wrp, div"
                )].filter((el) => {
                  if (!isVisible(el)) return false;
                  const t = norm(el.innerText || el.textContent);
                  return t.includes("商品类目") || t.includes("插入方式");
                });
                dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
                dlg = dialogs[0] || null;
              }
              if (!dlg) return [];

              const ignore = new Set([
                "程序化广告", "文中广告", "留言区广告", "关键词广告",
                "插入方式", "智能插入", "手动插入", "不展示文中广告",
                "商品类目", "全部类目", "保存设置", "保存为默认设置",
                "确认", "确定", "取消", "关闭"
              ]);
              const byText = new Map();
              for (const el of dlg.querySelectorAll("span, label, button, li, div, a")) {
                if (!isVisible(el)) continue;
                const t = norm(el.innerText || el.textContent);
                if (!t || t.length > 16 || ignore.has(t)) continue;
                if (t.includes(" ") || t.includes("，") || t.includes("。") || t.includes("；") || t.includes("：")) continue;
                const st = window.getComputedStyle(el);
                const r = el.getBoundingClientRect();
                if (r.width < 24 || r.width > 200 || r.height < 18 || r.height > 48) continue;
                const hasBorder = parseFloat(st.borderTopWidth || "0") > 0 || (st.backgroundColor && st.backgroundColor !== "rgba(0, 0, 0, 0)");
                const cls = String(el.className || "").toLowerCase();
                if (!hasBorder && !cls.includes("tag") && !cls.includes("item") && !cls.includes("category") && !cls.includes("chip")) continue;
                const selected = (
                  el.getAttribute("aria-checked") === "true"
                  || el.getAttribute("aria-pressed") === "true"
                  || /(^|[\\s_-])(selected|checked|active|current)([\\s_-]|$)/.test(cls)
                  || isGreen(st.color)
                  || isGreen(st.borderTopColor)
                  || Boolean(el.querySelector("input[type='checkbox']:checked"))
                );
                const prev = byText.get(t);
                if (!prev || el.querySelectorAll("*").length < prev.depth || selected) {
                  byText.set(t, { label: t, selected, depth: el.querySelectorAll("*").length });
                }
              }
              return [...byText.values()].map(({ label, selected }) => ({ label, selected }));
            }""",
            arg=is_iframe,
        ) or []

        available_labels = [str(c.get("label") or "") for c in chips if isinstance(c, dict)]
        already_selected = {str(c.get("label") or "") for c in chips if isinstance(c, dict) and c.get("selected")}
        chosen = _choose_ad_categories(available_labels)
        to_click = [label for label in chosen if label not in already_selected]

        if to_click:
            target_ctx.evaluate(
                """({labelsToClick, isIframe}) => {
                  const targetSet = new Set(labelsToClick || []);
                  const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
                  const isVisible = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  };
                  let dlg = null;
                  if (isIframe) {
                    dlg = document.body;
                  } else {
                    const dialogs = [...document.querySelectorAll(
                      ".weui-desktop-dialog, [role='dialog'], .dialog_wrp, div"
                    )].filter((el) => {
                      if (!isVisible(el)) return false;
                      const t = norm(el.innerText || el.textContent);
                      return t.includes("商品类目") || t.includes("插入方式");
                    });
                    dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
                    dlg = dialogs[0] || null;
                  }
                  if (!dlg) return 0;
                  const clicked = new Set();
                  const nodes = [...dlg.querySelectorAll("span, label, button, li, div, a")].filter((el) => {
                    if (!isVisible(el)) return false;
                    return targetSet.has(norm(el.innerText || el.textContent));
                  });
                  nodes.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
                  for (const el of nodes) {
                    const t = norm(el.innerText || el.textContent);
                    if (clicked.has(t)) continue;
                    el.click();
                    clicked.add(t);
                  }
                  return clicked.size;
                }""",
                arg={"labelsToClick": to_click, "isIframe": is_iframe},
            )
            page.wait_for_timeout(250)

        # Click '确认' (or '确定') inside the iframe/dialog; if inside an iframe and button lives in outer modal, try page too.
        confirm_js = """(isIframe) => {
          const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
          const isVisible = (el) => {
            if (!el) return false;
            const st = window.getComputedStyle(el);
            if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          let dlg = null;
          if (isIframe) {
            dlg = document.body;
          } else {
            const dialogs = [...document.querySelectorAll(
              ".weui-desktop-dialog, [role='dialog'], .dialog_wrp, div"
            )].filter((el) => {
              if (!isVisible(el)) return false;
              const t = norm(el.innerText || el.textContent);
              return t.includes("程序化广告") && (t.includes("确认") || t.includes("确定"));
            });
            dialogs.sort((a, b) => a.querySelectorAll("*").length - b.querySelectorAll("*").length);
            dlg = dialogs[0] || null;
          }
          if (!dlg) return false;
          const btns = [...dlg.querySelectorAll("button, a")].filter((el) => {
            if (!isVisible(el)) return false;
            const t = norm(el.innerText || el.textContent);
            return (t === "确认" || t === "确定") && !el.disabled && !String(el.className || "").includes("disabled");
          });
          if (btns.length > 0) {
            btns[0].click();
            return true;
          }
          return false;
        }"""
        confirmed = bool(target_ctx.evaluate(confirm_js, arg=is_iframe))
        if not confirmed and is_iframe:
            confirmed = bool(page.evaluate(confirm_js, arg=False))
        if not confirmed:
            print(f"  [InArticleAd] Slot {slot}: CONFIRM_BUTTON_NOT_FOUND | is_iframe={is_iframe}")
            return {"status": "CONFIRM_BUTTON_NOT_FOUND", "selected_categories": chosen}

        page.wait_for_timeout(1000)
        after = _read_in_article_ad_status(page)
        if after == "ENABLED":
            dialog_opened = False
            print(f"  [InArticleAd] Slot {slot}: ENABLED_SMART_INSERT (is_iframe={is_iframe}, categories={chosen or list(already_selected)})")
            return {"status": "ENABLED_SMART_INSERT", "selected_categories": chosen}
        print(f"  [InArticleAd] Slot {slot}: POST_CONFIRM_{after} (is_iframe={is_iframe}, categories={chosen})")
        return {"status": f"POST_CONFIRM_{after}", "selected_categories": chosen}
    except Exception as exc:
        diag = ""
        try:
            diag = str(page.evaluate(
                """() => {
                  const dlgs = [...document.querySelectorAll(".weui-desktop-dialog, [role='dialog'], .dialog_wrp")]
                    .filter((el) => {
                      const st = window.getComputedStyle(el);
                      const r = el.getBoundingClientRect();
                      return st && st.display !== "none" && st.visibility !== "hidden" && r.width > 0 && r.height > 0;
                    });
                  return dlgs.length ? String(dlgs[0].innerText || "").replace(/\\s+/g, " ").slice(0, 120) : "no_visible_dialog";
                }"""
            ) or "")
        except Exception:
            pass
        print(f"  [InArticleAd] Warning on slot {slot} (non-blocking): {exc} | dialog={diag}")
        return {"status": f"ERROR:{type(exc).__name__}", "selected_categories": []}
    finally:
        if dialog_opened:
            _close_ad_dialog_if_open(page)


def _open_collection_settings(page, selectors: dict, target: dict) -> None:
    """Follow the confirmed UI path: Next -> More Settings -> Collection."""
    configured_next = str(selectors.get("collection_next_step") or "").strip()
    configured_more = str(selectors.get("more_settings") or "").strip()
    if bool(configured_next) != bool(configured_more):
        raise NativeCollectionAssignmentError(
            "Configure both collection_next_step and more_settings selectors, or leave both blank "
            "to use the confirmed WeChat labels."
        )
    next_selector = configured_next or ':text-is("下一步")'
    more_selector = configured_more or ':text-is("更多设置")'
    page.locator(next_selector).wait_for(state="visible", timeout=10000)
    next_step = _one_visible(page, next_selector, "collection_next_step")
    next_step.click(timeout=8000)
    page.locator(more_selector).wait_for(state="visible", timeout=10000)
    more_settings = _one_visible(page, more_selector, "more_settings")
    more_settings.click(timeout=8000)
    collection_selector = selectors.get("collection_open", "")
    if not collection_selector:
        raise NativeCollectionAssignmentError("Local browser config is missing selectors.collection_open.")
    picker = page.locator(collection_selector)
    picker.wait_for(state="visible", timeout=10000)
    _one_visible(page, collection_selector, "collection_open")


def _capture_collection_diagnostic(page, *, account_key: str, appmsgid: str, error: Exception) -> str | None:
    """Keep local-only screenshot and DOM evidence for a failed UI transition."""
    try:
        from datetime import datetime
        diagnostic_dir = ROOT / "data" / "runtime" / "collection_diagnostics"
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
        stem = f"{account_key}_{appmsgid}_{stamp}"
        screenshot = diagnostic_dir / f"{stem}.png"
        page.screenshot(path=str(screenshot), full_page=True)
        (diagnostic_dir / f"{stem}.html").write_text(page.content(), encoding="utf-8")
        (diagnostic_dir / f"{stem}.error.txt").write_text(
            f"{type(error).__name__}: {error}\nURL: {page.url}\n", encoding="utf-8"
        )
        return str(screenshot)
    except Exception:
        return None


def _verify_account(page, selectors: dict, expected_name: str) -> None:
    if "/cgi-bin/appmsg" in str(getattr(page, "url", "")):
        return
    selector = selectors.get("account_name", "")
    if not selector:
        raise NativeCollectionAssignmentError(
            "Local browser config is missing selectors.account_name; account identity must be checked."
        )
    observed = _read_locator(_one_visible(page, selector, "account_name"))
    if observed != normalize_text(expected_name):
        raise NativeCollectionAssignmentError(
            f"Authenticated account mismatch: expected {expected_name!r}, observed {observed!r}."
        )


def assign_native_collections_on_page(
    page,
    *,
    account_key: str,
    account_display_name: str,
    appmsgid: str,
    token: str,
    targets: list[dict],
    browser_config_path: str | Path | None = None,
) -> dict:
    """Assign each saved article through the live editor, save, then reload/read back."""
    config_path = Path(browser_config_path) if browser_config_path else ROOT / "config" / "browser.json"
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    if not config_path.is_file():
        raise NativeCollectionAssignmentError(
            f"Native assignment requires local {config_path}; copy config/browser.example.json and inspect the live editor."
        )
    config = read_json(config_path)
    selectors = config.get("selectors", {})
    required = (
        "account_name", "title", "collection_article_item", "collection_open",
        "collection_search", "collection_option", "collection_confirm", "collection_selected",
        "save_draft",
    )
    missing = [key for key in required if not selectors.get(key)]
    if missing:
        raise NativeCollectionAssignmentError(
            "Native collection UI selectors are not configured: " + ", ".join(f"selectors.{key}" for key in missing)
        )
    if "collection_unassigned_text" not in config:
        raise NativeCollectionAssignmentError("collection_unassigned_text must be configured from the live editor.")
    unassigned_text = normalize_text(config.get("collection_unassigned_text"))

    editor_url = build_editor_url(appmsgid, token)
    _goto_editor(page, editor_url)
    page.wait_for_timeout(1200)
    opened = parse_qs(urlsplit(page.url).query).get("appmsgid", [""])[0]
    if opened != str(appmsgid):
        raise NativeCollectionAssignmentError(
            f"WeChat did not open the requested saved draft (expected appmsgid={appmsgid}, observed={opened!r})."
        )
    _verify_account(page, selectors, account_display_name)
    _dismiss_education_dialog(page)

    # Each article follows the confirmed UI path. Already-correct assignments remain idempotent.
    slot_errors: list[str] = []
    original_actions: dict[int, str] = {}
    ad_actions: dict[int, dict[str, Any]] = {}
    for batch_attempt in range(2):
        slot_errors = []
        transient_retry = False
        for target in targets:
            try:
                _current_article(page, selectors, target)
                slot_num = int(target.get("slot") or 0)
                if slot_num >= 2:
                    orig_res = _declare_original_on_current_article(page, target)
                    original_actions[slot_num] = orig_res
                else:
                    original_actions[slot_num] = "SKIPPED_SLOT1"
                try:
                    ad_actions[slot_num] = _configure_in_article_ad_on_current_article(page, account_key, target)
                except Exception as ad_exc:
                    print(f"  [InArticleAd] Unexpected non-blocking error on slot {slot_num}: {ad_exc}")
                    ad_actions[slot_num] = {"status": f"ERROR:{type(ad_exc).__name__}", "selected_categories": []}
                selected = _read_selected_collection(page, selectors)
                expected = target["collection_name"]
                if selected == expected:
                    continue
                _select_one_collection(page, selectors, target, unassigned_text)
            except Exception as exc:
                is_transient = (not isinstance(exc, NativeCollectionAssignmentError)) or ("matched=0." in str(exc))
                if batch_attempt == 0 and is_transient:
                    transient_retry = True
                    break
                screenshot = _capture_collection_diagnostic(
                    page, account_key=account_key, appmsgid=str(appmsgid), error=exc
                )
                msg = f"slot={target.get('slot')}: {exc}"
                if screenshot:
                    msg += f" (screenshot: {screenshot})"
                slot_errors.append(msg)
                # Do not navigate to another article while a failed picker/dialog may still
                # cover the editor. Abort the batch before any further UI interaction.
                break
        if not transient_retry:
            break
        _goto_editor(page, editor_url)
        page.wait_for_timeout(1200)
        _verify_account(page, selectors, account_display_name)
        _dismiss_education_dialog(page)

    if slot_errors:
        raise NativeCollectionAssignmentError(
            "Native collection assignment failed before save: " + " | ".join(slot_errors)
        )

    markers = config.get("save_success_markers", [])
    if not isinstance(markers, list) or not markers or not all(isinstance(x, str) and x.strip() for x in markers):
        raise NativeCollectionAssignmentError(
            "save_success_markers must contain text observed after a successful draft save."
        )
    before = page.locator("body").inner_text()
    visible_before = [marker for marker in markers if marker in before]
    if visible_before:
        # WeChat's editor often displays an auto-save "已保存" notice after slot edits.
        # Wait briefly for any transient toast to clear; if a persistent header status
        # remains visible, still click Save and rely on the authoritative reload +
        # server read-back verification immediately below.
        try:
            page.wait_for_function(
                "(markers) => !markers.some(marker => (document.body?.innerText || '').includes(marker))",
                arg=markers,
                timeout=4000,
            )
            visible_before = []
        except Exception:
            pass
    save_button = _one_visible(page, selectors.get("save_draft", ""), "save_draft")
    save_button.click(timeout=8000)
    if visible_before:
        page.wait_for_timeout(2500)
    else:
        page.wait_for_function(
            "(markers) => markers.some(marker => (document.body?.innerText || '').includes(marker))",
            arg=markers,
            timeout=int(config.get("save_timeout_ms", 20000)),
        )

    # Re-open the persisted editor state. A toast alone is not sufficient evidence.
    _goto_editor(page, editor_url)
    page.wait_for_timeout(1200)
    opened = parse_qs(urlsplit(page.url).query).get("appmsgid", [""])[0]
    if opened != str(appmsgid):
        raise NativeCollectionAssignmentError("Saved draft could not be reopened for collection read-back.")
    _verify_account(page, selectors, account_display_name)
    _dismiss_education_dialog(page)
    verified = []
    for target in targets:
        _current_article(page, selectors, target)
        observed = _read_selected_collection(page, selectors)
        if observed != target["collection_name"]:
            raise NativeCollectionAssignmentError(
                f"Persisted collection read-back failed for slot {target['slot']}: "
                f"expected {target['collection_name']!r}, observed {observed!r}."
            )
        slot_num = int(target.get("slot") or 0)
        persisted_orig = "SKIPPED_SLOT1" if slot_num <= 1 else _read_original_status(page)
        ad_eligible = str(account_key or "").strip().lower() in IN_ARTICLE_AD_ACCOUNTS
        persisted_ad = _read_in_article_ad_status(page) if ad_eligible else "SKIPPED_ACCOUNT"
        ad_info = ad_actions.get(slot_num) or {}
        verified.append({
            "slot": target["slot"],
            "title": target["title"],
            "pillar_id": target["pillar_id"],
            "album_id": target["album_id"],
            "collection_name": target["collection_name"],
            "status": "DRAFT_SELECTION_VERIFIED",
            "original_status": persisted_orig,
            "original_action": original_actions.get(slot_num, "SKIPPED_SLOT1" if slot_num <= 1 else "UNAVAILABLE"),
            "ad_status": persisted_ad,
            "ad_action": ad_info.get("status", "SKIPPED_ACCOUNT" if not ad_eligible else "UNAVAILABLE"),
            "ad_categories": ad_info.get("selected_categories", []),
        })
    return {
        "verified": True,
        "collection_state": "DRAFT_SELECTION_VERIFIED",
        "native_album_membership": "PENDING_PUBLICATION",
        "verification_scope": "SAVED_DRAFT_EDITOR_READBACK",
        "targets": verified,
        "note": (
            "The native collection selection was saved in the draft editor and read back after reopening. "
            "Public album visibility still depends on later publication and is not claimed here."
        ),
    }


def _targets_from_record(record: dict) -> list[dict]:
    targets = record.get("collection_targets") or record.get("details", {}).get("collection_targets") or []
    titles = record.get("details", {}).get("titles", [])
    pillar_ids = record.get("details", {}).get("pillar_ids", [])
    normalized = []
    for index, item in enumerate(targets):
        target = dict(item)
        if not target.get("title") and index < len(titles):
            target["title"] = titles[index]
        if not target.get("pillar_id") and index < len(pillar_ids):
            target["pillar_id"] = pillar_ids[index]
        # Always re-resolve against the current account-scoped local mapping. A stale or
        # manually edited ledger must never redirect an article to an unrelated album.
        _, account, collection = resolve_collection(record["account_key"], target.get("pillar_id", ""))
        album_id = album_id_from_url(collection["url"])
        if target.get("collection_name") and target["collection_name"] != collection["name"]:
            raise NativeCollectionAssignmentError("Saved ledger collection name no longer matches the current pillar mapping.")
        if target.get("album_id") and str(target["album_id"]) != album_id:
            raise NativeCollectionAssignmentError("Saved ledger album_id no longer matches the current pillar mapping.")
        target["collection_name"] = collection["name"]
        target["collection_url"] = collection["url"]
        target["album_id"] = album_id
        target.setdefault("slot", index + 1)
        normalized.append(target)
    if not normalized and titles and pillar_ids and len(titles) == len(pillar_ids):
        for index, (title, pillar_id) in enumerate(zip(titles, pillar_ids), 1):
            _, _, collection = resolve_collection(record["account_key"], pillar_id)
            normalized.append({
                "slot": index, "title": title, "pillar_id": pillar_id,
                "collection_name": collection["name"], "collection_url": collection["url"],
                "album_id": album_id_from_url(collection["url"]),
            })
    if not normalized:
        raise NativeCollectionAssignmentError("Delivery ledger has no complete title/pillar targets for this saved draft.")
    return normalized


def inspect_saved_draft(account_key: str, appmsgid: str, *, headed: bool = False,
                       hold_open: bool = False,
                       accounts_config: Path | None = None) -> int:
    """Read-only inspection of the actual saved multi-article editor and its visible controls."""
    context = None
    try:
        account = load_account(account_key, accounts_config)
        profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
        if not profile.is_absolute():
            profile = ROOT / profile
        if not profile.is_dir():
            raise NativeCollectionAssignmentError(
                f"Persistent Edge profile does not exist: {profile}. "
                "Inspection will not create or replace a browser profile."
            )
        from playwright.sync_api import sync_playwright
        from scripts.browser_control import (
            page_probe, classify_auth_state, _read_configured_account_identity,
        )

        browser_config_path = ROOT / "config" / "browser.json"
        if not browser_config_path.is_file():
            raise NativeCollectionAssignmentError(
                f"Browser config is missing: {browser_config_path}"
            )
        browser_config = read_json(browser_config_path)
        selectors = browser_config.get("selectors", {})
        account_selector = selectors.get("account_name", "")
        expected_account = str(account.get("display_name") or "").strip()
        if not expected_account or not account_selector:
            raise NativeCollectionAssignmentError(
                "Cannot positively verify the configured account identity; inspection is blocked."
            )

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                str(profile), channel="msedge", headless=not headed,
                viewport={"width": 1440, "height": 1000},
                args=["--no-first-run", "--disable-background-networking"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            observed_account, identity_error = _read_configured_account_identity(
                page, account_selector
            )
            auth_state, auth_reason = classify_auth_state(
                page_probe(page),
                expected_account=expected_account,
                observed_account=observed_account,
            )
            if auth_state != "authenticated":
                raise NativeCollectionAssignmentError(
                    f"Existing Edge profile is not positively authenticated for {account_key} "
                    f"(reason={identity_error or auth_reason}). No QR/login window was opened, "
                    "and the profile was not cleared or recreated."
                )
            token = _read_session_token(page)
            if not token:
                raise NativeCollectionAssignmentError(
                    "The authenticated homepage did not expose a session token in its URL or links. "
                    "This does not prove the session expired; inspection stopped without opening QR/login."
                )
            editor_url = build_editor_url(appmsgid, token)
            page.goto(editor_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            opened = parse_qs(urlsplit(page.url).query).get("appmsgid", [""])[0]
            if opened != str(appmsgid):
                raise NativeCollectionAssignmentError("The requested saved multi-article draft did not open.")
            _verify_account(page, selectors, expected_account)

            def capture_visible_controls() -> dict:
                return page.evaluate(r"""() => {
                  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                  const describe = e => {
                    const attrs = {};
                    for (const name of ['id','role','type','name','placeholder','aria-label','title',
                                        'data-testid','data-role','contenteditable','aria-selected',
                                        'aria-checked']) {
                      const value = e.getAttribute(name);
                      if (value) attrs[name] = value.slice(0,120);
                    }
                    const classes = typeof e.className === 'string' ? e.className.trim().split(/\s+/).slice(0,5) : [];
                    const selector = e.id ? '#' + CSS.escape(e.id)
                      : e.getAttribute('data-testid') ? '[data-testid="' + CSS.escape(e.getAttribute('data-testid')) + '"]'
                      : classes.length ? e.tagName.toLowerCase() + classes.map(x => '.' + CSS.escape(x)).join('')
                      : e.tagName.toLowerCase();
                    let count = 0;
                    try { count = document.querySelectorAll(selector).length; } catch (_) {}
                    return {
                      tag:e.tagName.toLowerCase(), selector, selector_match_count:count,
                      text:(e.innerText || e.getAttribute('aria-label') || e.getAttribute('placeholder') || '').trim().slice(0,100),
                      attributes:attrs
                    };
                  };
                  const nodes = [...document.querySelectorAll(
                    'button,[role=button],input,textarea,[role=tab],[role=option],[contenteditable=true],li,[aria-selected],[aria-checked]'
                  )].filter(visible);
                  const sanitizedUrl = location.origin + location.pathname
                    + (new URL(location.href).searchParams.has('appmsgid')
                        ? '?appmsgid=' + encodeURIComponent(new URL(location.href).searchParams.get('appmsgid'))
                        : '');
                  return {
                    url:sanitizedUrl,
                    title:document.title,
                    candidates:nodes.slice(0,220).map(describe),
                    frames:[...document.querySelectorAll('iframe')].map(e => ({
                      id:e.id||null,title:e.title||null,name:e.name||null
                    }))
                  };
                }""")

            before_picker = capture_visible_controls()
            after_picker = None
            if hold_open:
                if not headed:
                    raise NativeCollectionAssignmentError("--hold-open requires --headed.")
                if not sys.stdin.isatty():
                    raise NativeCollectionAssignmentError(
                        "--hold-open requires an interactive PowerShell terminal."
                    )
                print(
                    "READ-ONLY INSPECTION: the existing saved draft is open in Edge. "
                    "In that window, open the collection picker for an existing article. "
                    "Do NOT select a collection, click Confirm, or click Save. "
                    "Return here and press Enter to capture the visible controls.",
                    flush=True,
                )
                input()
                page.wait_for_timeout(500)
                after_picker = capture_visible_controls()

            print(json.dumps({
                "status": "saved_draft_editor_inspection_only",
                "account": account_key,
                "appmsgid": str(appmsgid),
                "before_picker": before_picker,
                "after_picker": after_picker,
                "instruction": (
                    "Use only candidates with selector_match_count=1 and verify each against the live page. "
                    "The inspector did not select a collection, confirm a choice, change article content, "
                    "save the draft, publish, or mass-send."
                ),
            }, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        print(json.dumps({
            "status": "saved_draft_inspection_failed",
            "account": account_key,
            "appmsgid": str(appmsgid),
            "error_type": type(exc).__name__,
            "message": str(exc)[:600],
            "note": "Inspection is read-only; no draft save, publication or mass-send was attempted.",
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


def run_repair(account_key: str, appmsgid: str, *, headed: bool = False,
               accounts_config: Path | None = None, browser_config: Path | None = None,
               ledger_path: Path | None = None) -> int:
    ledger = DraftDeliveryLedger(ledger_path or ROOT / "data/runtime/draft_delivery_ledger.json")
    try:
        found = ledger.find_by_appmsgid(account_key, appmsgid)
        if not found:
            raise NativeCollectionAssignmentError(
                "No delivery-ledger record matches this account and appmsgid; do not guess which articles to assign."
            )
        key, record = found["key"], found["record"]
        if record.get("state") in {"SUBMITTING", "OUTCOME_UNKNOWN"}:
            raise NativeCollectionAssignmentError(
                f"Draft state is {record.get('state')}; reconcile draft creation before collection assignment."
            )
        targets = _targets_from_record(record)
        account = load_account(account_key, accounts_config)
        profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
        if not profile.is_absolute():
            profile = ROOT / profile
        if not profile.is_dir():
            raise NativeCollectionAssignmentError(
                f"Persistent Edge profile does not exist: {profile}. "
                "Collection repair will not create or replace a browser profile."
            )
        from playwright.sync_api import sync_playwright
        from scripts.browser_control import (
            page_probe, classify_auth_state, _read_configured_account_identity,
        )

        browser_config_path = Path(browser_config) if browser_config else ROOT / "config/browser.json"
        if not browser_config_path.is_absolute():
            browser_config_path = ROOT / browser_config_path
        if not browser_config_path.is_file():
            raise NativeCollectionAssignmentError(
                f"Browser config is missing: {browser_config_path}"
            )
        browser_cfg = read_json(browser_config_path)
        selectors = browser_cfg.get("selectors", {})
        account_selector = selectors.get("account_name", "")
        expected_account = str(account.get("display_name") or "").strip()
        if not expected_account or not account_selector:
            raise NativeCollectionAssignmentError(
                "Cannot positively verify the configured account identity; collection repair is blocked."
            )

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                str(profile), channel="msedge", headless=not headed,
                viewport={"width": 1440, "height": 1000},
                args=["--no-first-run", "--disable-background-networking"],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1500)
                observed_account, identity_error = _read_configured_account_identity(
                    page, account_selector
                )
                auth_state, auth_reason = classify_auth_state(
                    page_probe(page),
                    expected_account=expected_account,
                    observed_account=observed_account,
                )
                if auth_state != "authenticated":
                    raise NativeCollectionAssignmentError(
                        f"Existing Edge profile is not positively authenticated for {account_key} "
                        f"(reason={identity_error or auth_reason}). No QR/login window was opened, "
                        "and the profile was not cleared or recreated."
                    )
                token = _read_session_token(page)
                if not token:
                    raise NativeCollectionAssignmentError(
                        "The authenticated homepage did not expose a session token in its URL or same-origin links. "
                        "This does not prove the session expired; collection repair stopped without opening QR/login."
                    )
                result = assign_native_collections_on_page(
                    page, account_key=account_key, account_display_name=expected_account,
                    appmsgid=appmsgid, token=token, targets=targets,
                    browser_config_path=browser_config_path,
                )
            finally:
                context.close()
        ledger.transition(
            key, "COLLECTION_CONFIGURED", **result,
            collection_targets=result["targets"],
            delivery_state="DRAFT_CREATED_COLLECTION_CONFIGURED",
        )
        print(json.dumps({
            "status": "DRAFT_SELECTION_VERIFIED",
            "account": account_key,
            "appmsgid": str(appmsgid),
            "verification_scope": result["verification_scope"],
            "native_album_membership": result["native_album_membership"],
            "targets": result["targets"],
            "note": result["note"],
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        try:
            if "key" in locals():
                ledger.transition(
                    key, "COLLECTION_PENDING",
                    collection_state="NATIVE_ASSIGNMENT_PENDING",
                    collection_error=f"{type(exc).__name__}: {str(exc)[:500]}",
                    delivery_state="DRAFT_CREATED_COLLECTION_PENDING",
                )
        except Exception:
            pass
        print(json.dumps({
            "status": "NATIVE_ASSIGNMENT_PENDING",
            "account": account_key,
            "appmsgid": str(appmsgid),
            "error_type": type(exc).__name__,
            "message": str(exc)[:600],
            "note": "The saved draft is preserved. No duplicate draft, publication or mass-send was attempted.",
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2



def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect, assign and verify native WeChat collections on saved drafts.")
    parser.add_argument("action", choices=("inspect", "assign"), nargs="?", default="assign")
    parser.add_argument("--account", required=True)
    parser.add_argument("--appmsgid", required=True)
    parser.add_argument("--accounts-config", type=Path)
    parser.add_argument("--browser-config", type=Path, default=ROOT / "config/browser.json")
    parser.add_argument("--ledger", type=Path, default=ROOT / "data/runtime/draft_delivery_ledger.json")
    parser.add_argument("--headed", action="store_true", help="Open Edge visibly; this does not bypass QR/2FA.")
    parser.add_argument(
        "--hold-open", action="store_true",
        help="For read-only inspect: keep the headed saved editor open while you reveal the collection picker, then press Enter to capture its DOM.",
    )
    args = parser.parse_args()
    if args.action == "inspect":
        return inspect_saved_draft(
            args.account, args.appmsgid, headed=args.headed, hold_open=args.hold_open,
            accounts_config=args.accounts_config,
        )
    if args.hold_open:
        parser.error("--hold-open is available only with the inspect action.")
    return run_repair(
        args.account, args.appmsgid, headed=args.headed,
        accounts_config=args.accounts_config, browser_config=args.browser_config,
        ledger_path=args.ledger,
    )


if __name__ == "__main__":
    raise SystemExit(main())
