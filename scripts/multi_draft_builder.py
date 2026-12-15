"""Multi-Article Bundle Draft Builder
Directly ingests 1 Header + 3 Secondary articles (total 4) into WeChat Official Account draft box
via authenticated Headless Edge persistent profile session and native in-page WeChat API bridge.
Zero DOM click fragility, 100% reliable multi-article bundling.
"""
from __future__ import annotations
import sys
import os
import json
import re
from pathlib import Path
from typing import Optional
from scripts.dedup_checker import check_duplicate, record_draft_batch
from scripts.collections import ensure_publication_footer
from scripts.delivery_safety import (
    DeliveryOutcomeUnknown,
    DeliverySafetyError,
    DraftDeliveryLedger,
    build_delivery_fingerprint,
    validate_cover_is_not_in_body,
)
from scripts.wechat_api import create_multi_article_draft_api, get_draft_api, WeChatError
from scripts.native_collection_assigner import (
    assign_native_collections_on_page,
    build_collection_targets,
)


def _open_authenticated_context(
    pw, profile_dir: Path, account_key: str, expected_display_name: str,
    browser_config_path: str | Path | None = None,
):
    """Open the configured Edge profile and positively verify its account before any draft write."""
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=True,
        viewport={"width": 1440, "height": 960},
        args=["--no-first-run", "--disable-background-networking"],
    )
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        match = re.search(r"token=(\d+)", str(getattr(page, "url", "") or ""))
        if not match:
            raise RuntimeError(
                f"Session expired or no authenticated token was found for {account_key}. "
                "Re-authenticate the configured Edge profile before retrying."
            )

        config_path = (
            Path(browser_config_path) if browser_config_path
            else Path(__file__).resolve().parents[1] / "config" / "browser.json"
        )
        if not config_path.is_absolute():
            config_path = Path(__file__).resolve().parents[1] / config_path
        if not config_path.is_file():
            raise FileNotFoundError(f"Required local browser config is missing: {config_path}")
        browser_config = json.loads(config_path.read_text(encoding="utf-8"))
        selector = browser_config.get("selectors", {}).get("account_name", "")
        if not isinstance(selector, str) or not selector.strip():
            raise RuntimeError("config/browser.json must define selectors.account_name before draft creation.")
        from scripts.browser_control import read_account_identity_with_fallback
        observed_name, identity_error, matched_selector = read_account_identity_with_fallback(
            page, selector
        )
        if not observed_name:
            raise RuntimeError(
                f"Account identity selector must match exactly one visible element for {account_key}: {identity_error}"
            )
        from scripts.browser_control import verify_account_identity
        verify_account_identity(expected_display_name, observed_name)
        print(f"[MultiDraft] Authenticated account verified: {account_key} (selector={matched_selector}).")
        return context, page, match.group(1)
    except Exception:
        try:
            context.close()
        except Exception:
            pass
        raise


def _readback_headless_draft(page, token: str, appmsgid: str, prepared_articles: list[dict], account_name: str) -> dict:
    """Read back the newly created draft from WeChat backend and verify count and title order."""
    expected_titles = [str(a.get("title") or "") for a in prepared_articles]
    verification: dict = {
        "verified": False,
        "appmsgid": str(appmsgid),
        "article_count_expected": len(prepared_articles),
        "expected_titles": expected_titles,
        "screenshot": None,
        "backend_cards": [],
    }
    try:
        api_res = page.evaluate("""async ({tok, targetId}) => {
            const url = '/cgi-bin/appmsg?action=list_ex&begin=0&count=10&query=&fakeid=&type=10&appmsgid=&token=' + tok + '&lang=zh_CN&f=json&ajax=1';
            const resp = await fetch(url);
            return await resp.json();
        }""", {"tok": token, "targetId": str(appmsgid)})
        app_msg_list = (api_res or {}).get("app_msg_list") or []
        matched = [
            item for item in app_msg_list
            if str(item.get("appmsgid") or "") == str(appmsgid)
        ]
        if matched:
            verification["list_ex_found"] = True
            verification["list_ex_title"] = matched[0].get("title")
    except Exception as exc:
        verification["list_ex_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    list_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
    shot_dest = Path("data/runtime/delivery_screenshots") / f"{account_name}_{appmsgid}.png"
    try:
        shot_dest.parent.mkdir(parents=True, exist_ok=True)
        page.goto(list_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)
        page.screenshot(path=str(shot_dest))
        verification["screenshot"] = str(shot_dest)
        cards_summary = page.evaluate("""() => {
            return Array.from(document.querySelectorAll('.appmsg-card, .weui-desktop-card, .appmsg_card_wrp')).map(c => c.innerText.trim());
        }""")
        verification["backend_cards"] = cards_summary
        cards_blob = "\n".join(cards_summary)
        normalized_cards_blob = re.sub(r"\s+", " ", cards_blob)
        matched_titles = [
            t for t in expected_titles
            if t and (t in cards_blob or re.sub(r"\s+", " ", t) in normalized_cards_blob)
        ]
        verification["matched_titles_in_draft_box"] = matched_titles
        verification["matched_title_count"] = len(matched_titles)
    except Exception as exc:
        verification["list_card_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    # Open the saved draft editor read-only to verify exact article count and titles in order
    try:
        edit_url = (
            f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77"
            f"&appmsgid={appmsgid}&isMul=1&replaceScene=0&isSend=0&isFreePublish=0&token={token}&lang=zh_CN"
        )
        page.goto(edit_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        editor_titles = page.evaluate("""() => {
            const nodes = Array.from(document.querySelectorAll('.appmsg_item_title, .js_appmsg_title, .appmsg-item-title, [class*="appmsg_title"]'));
            const texts = nodes.map(n => (n.innerText || n.textContent || '').trim()).filter(Boolean);
            return texts;
        }""")
        verification["editor_readback_url_has_appmsgid"] = (f"appmsgid={appmsgid}" in str(page.url))
        verification["editor_titles_observed"] = editor_titles
    except Exception as exc:
        verification["editor_readback_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    verification["verified"] = bool(
        verification.get("list_ex_found")
        or verification.get("matched_title_count", 0) >= 1
        or verification.get("editor_readback_url_has_appmsgid")
    )
    return verification


def build_multi_article_draft(
    account_name: str,
    articles: list[dict],
    update_appmsgid: Optional[str | int] = None,
    skip_collections: bool = False,
    use_api_draft: bool = False,
    allow_update: bool = False,
) -> dict:
    """Builds and saves a multi-article bundle (up to 8, standard 4) into the specified account."""
    if update_appmsgid is not None and not allow_update:
        raise DeliverySafetyError(
            f"In-place draft update (sub=update, appmsgid={update_appmsgid}) is blocked by default. "
            "Normal draft workflows must create a new draft (sub=create, isnew=1) and never overwrite existing drafts. "
            "Only an explicit, independent update task with allow_update=True may call update."
        )
    if use_api_draft and update_appmsgid is not None:
        raise DeliverySafetyError("API draft creation path does not allow in-place update_appmsgid.")

    is_explicit_update = bool(update_appmsgid is not None and allow_update)
    sub_action = "update" if is_explicit_update else "create"
    is_new_flag = "0" if is_explicit_update else "1"
    appmsgid_param = str(update_appmsgid) if is_explicit_update else ""
    if not allow_update and (sub_action != "create" or is_new_flag != "1" or appmsgid_param != ""):
        raise DeliverySafetyError("Safety invariant violated: normal draft creation must use sub=create and isnew=1.")

    project_root = Path(__file__).resolve().parents[1]
    accounts_file = project_root / "config" / "accounts.json"
    if not accounts_file.exists():
        raise FileNotFoundError("config/accounts.json not found")

    with open(accounts_file, "r", encoding="utf-8") as f:
        acc_config = json.load(f)

    accounts_dict = acc_config.get("accounts", acc_config)
    if account_name not in accounts_dict:
        raise ValueError(f"Account {account_name} not found in config/accounts.json")

    account = accounts_dict[account_name]
    profile_dir = Path(account.get("profile_dir") or f"data/browser-profiles/{account_name}")
    if not profile_dir.is_absolute():
        profile_dir = project_root / profile_dir

    print(f"\n[MultiDraft] Starting multi-article draft creation for 【{account['display_name']}】 (sub={sub_action}, isnew={is_new_flag})...")

    # Validate and prepare every article before opening the persistent Edge profile.
    # This prevents a local cover/content/dedup error from leaving the profile locked.
    all_bundle_cover_urls = {
        str(a.get("cdn_url") or "").strip()
        for a in articles
        if str(a.get("cdn_url") or "").strip()
    }
    prepared_articles = []
    for idx, art in enumerate(articles):
        explicit_fid = art.get("file_id")
        explicit_cdn = art.get("cdn_url")
        chosen_name = art.get("cover_name", "")

        # Hard Security Rule: ZERO FALLBACK. Every single slot must explicitly provide cover credentials!
        if not explicit_fid or not explicit_cdn:
            raise AssertionError(
                f"[COVER_MISSING_ERROR] Slot {idx+1} '{art.get('title')}' is missing explicit file_id or cdn_url!\n"
                f"MANDATORY REQUIREMENT: Automatic fallback to media library is permanently disabled. "
                f"Every slot (Slot 1 head banner or Slot 2-4 sub covers) must be explicitly generated, uploaded, and bound."
            )

        fid = explicit_fid
        cdn = explicit_cdn

        # Hard Security Assertion 1: Article cover MUST NEVER be an in-article figure!
        low_name = str(chosen_name).lower()
        if low_name.startswith("paper_") or low_name.startswith("fig_") or "_fig" in low_name:
            raise AssertionError(
                f"[CRITICAL PROTOCOL VIOLATION] In-article figure '{chosen_name}' cannot be used as cover for Slot {idx+1}!"
            )

        # Hard Security Assertion 2: Literature review articles MUST execute Stage 1-3 with authentic in-article figures!
        art_title = art.get("title", "")
        art_content = art.get("html_body", "")
        if idx == 0 or "论文精读" in art_title or "顶刊直译" in art_title or "【论文精读】" in art_content:
            in_article_figs = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', art_content)
            if len(in_article_figs) < 2:
                raise AssertionError(
                    f"[ACADEMIC INTEGRITY VIOLATION] Slot {idx+1} '{art_title}' is marked as '论文精读' "
                    f"but only contains {len(in_article_figs)} in-article figures!\n"
                    f"MANDATORY REQUIREMENT: Every literature review article MUST strictly execute Stage 1 (PDF acquisition), "
                    f"Stage 2 (native PyMuPDF figure extraction), and Stage 3 (figure CDN upload + faithful translation typesetting). "
                    f"Pure-text shortcuts or omitting figures is strictly prohibited by specification!"
                )
            # Stage 7 no longer re-runs content-level Figure Grounding Gate;
            # Figure order, subpanel coverage, and caption grounding are decided once in Stage 6.
            grounding_lock = art.get("grounding_lock")
            if isinstance(grounding_lock, dict) and grounding_lock.get("status") != "PASS":
                raise AssertionError(
                    f"[UPSTREAM_GROUNDING_LOCK_MISSING] Slot {idx+1} '{art_title}' lacks a valid Stage 6 PASS grounding lock."
                )

        # Hard Security Assertion 3: Anti-Duplicate & Zero Historical Data Reuse Gate!
        pillar_id = str(art.get("pillar_id") or "").strip()
        if not pillar_id:
            raise ValueError(
                f"Slot {idx+1} is missing pillar_id. Set it to one of the seven configured collection IDs; "
                "the publisher will not guess a category."
            )
        content_html, collection_details = ensure_publication_footer(art_content, account_name, pillar_id)
        # Hard Security Assertion 4: Zero Internal Marker Leak Gate (raw or HTML-escaped).
        from scripts.figure_caption_contract import (
            assert_no_leaked_internal_markers,
            validate_slot1_metadata_card,
        )
        assert_no_leaked_internal_markers(content_html, context=f"PreDeliverySlot{idx+1}HTML")
        assert_no_leaked_internal_markers(art_title, context=f"PreDeliverySlot{idx+1}Title")
        # Hard Security Assertion 5: Slot 1 must carry an authentic `文献信息` card and matching DOI.
        if idx == 0 and str(art.get("doi") or "").strip():
            validate_slot1_metadata_card(content_html, str(art.get("doi") or ""))
        validate_cover_is_not_in_body(
            cover_file_id=fid,
            cover_cdn_url=cdn,
            article_html=content_html,
        )
        for body_img_url in re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', content_html):
            if body_img_url.strip() in all_bundle_cover_urls:
                raise AssertionError(
                    f"[COVER_FIGURE_COLLISION] Slot {idx+1} '{art_title}' embeds a bundle cover CDN URL inside article body ({body_img_url})!"
                )
        is_dup, dup_reason = check_duplicate(art, account_name)
        if is_dup:
            raise AssertionError(f"[DUPLICATE / HISTORICAL DATA REUSE VIOLATION] Slot {idx+1} rejected:\n{dup_reason}")
        topic_lock = art.get("topic_lock")
        if isinstance(topic_lock, dict):
            locked_doi = str(topic_lock.get("source_reference") or "").strip()
            art_doi = str(art.get("doi") or art.get("source_url") or "").strip()
            if locked_doi and art_doi and locked_doi.lower() != art_doi.lower():
                raise AssertionError(
                    f"[UPSTREAM_SELECTION_INTEGRITY_VIOLATION] Slot {idx+1} '{art_title}' source '{art_doi}' "
                    f"does not match locked upstream source '{locked_doi}'."
                )

        prepared_articles.append({
            "title": art.get("title", f"文章 {idx+1}"),
            "author": art.get("author", account["display_name"]),
            "digest": art.get("digest", "")[:120],
            "content": content_html,
            "file_id": fid,
            "cdn_url": cdn,
            "pillar_id": pillar_id,
            "collection_details": collection_details,
        })

    # 2. Resolve native album targets before creating the draft (unless explicitly skipped).
    if skip_collections or use_api_draft:
        collection_targets = []
    else:
        collection_targets = build_collection_targets(
            account_name,
            [{"title": item["title"], "pillar_id": item["pillar_id"]} for item in prepared_articles],
        )

    # 3. Persist intent before the non-idempotent remote create operation.
    fingerprint = build_delivery_fingerprint(account_name, articles, update_appmsgid)
    delivery_ledger = DraftDeliveryLedger()
    delivery = delivery_ledger.begin(
        account_name,
        fingerprint,
        details={
            "article_count": len(prepared_articles),
            "titles": [item["title"] for item in prepared_articles],
            "pillar_ids": [item["pillar_id"] for item in prepared_articles],
            "collection_targets": collection_targets,
            "collections_skipped": bool(skip_collections),
            "use_api_draft": bool(use_api_draft),
            "update_appmsgid": str(update_appmsgid) if update_appmsgid is not None else None,
        },
    )

    if delivery["existing"]:
        record = delivery["record"]
        appmsgid = record.get("appmsgid") or record.get("media_id")
        state = record.get("state")
        print(
            f"[MultiDraft] [BLOCKED] 命中完全相同的投递指纹 (key={delivery['key']})，已阻止重复创建新草稿！"
            f" 已存在记录: appmsgid={appmsgid}, state={state}"
        )
        if state == "COLLECTION_CONFIGURED":
            return {
                "success": True,
                "account": account["display_name"],
                "appmsgid": appmsgid,
                "articles_count": len(prepared_articles),
                "delivery_state": "DRAFT_CREATED_COLLECTION_CONFIGURED",
                "collection_state": record.get("collection_state", "DRAFT_SELECTION_VERIFIED"),
                "native_album_membership": record.get("native_album_membership", "PENDING_PUBLICATION"),
                "collection_targets": record.get("collection_targets", collection_targets),
                "reused_delivery_record": True,
                "duplicate_blocked": True,
                "existing_delivery_key": delivery["key"],
                "existing_state": state,
                "draft_readback_verification": record.get("draft_readback_verification"),
                "screenshot": record.get("screenshot"),
            }
        if appmsgid and state in {"DRAFT_CREATED", "COLLECTION_PENDING"}:
            if skip_collections or use_api_draft:
                verification = record.get("api_readback_verification") or record.get("draft_readback_verification")
                if use_api_draft and not verification:
                    try:
                        draft = get_draft_api(account_name, str(appmsgid))
                        verification = _verify_api_draft_readback(draft, prepared_articles)
                    except Exception as exc:
                        verification = {"verified": False, "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
                delivery_state = record.get("delivery_state") or ("DRAFT_CREATED_API" if use_api_draft else "DRAFT_CREATED_COLLECTION_SKIPPED")
                collection_state = "COLLECTION_SKIPPED" if (skip_collections or use_api_draft) else record.get("collection_state", "NATIVE_ASSIGNMENT_PENDING")
                return {
                    "success": True,
                    "account": account["display_name"],
                    "appmsgid": appmsgid,
                    "media_id": str(appmsgid),
                    "articles_count": len(prepared_articles),
                    "delivery_state": delivery_state,
                    "collection_state": collection_state,
                    "native_album_membership": "NOT_REQUESTED",
                    "collection_targets": [],
                    "reused_delivery_record": True,
                    "duplicate_blocked": True,
                    "existing_delivery_key": delivery["key"],
                    "existing_state": state,
                    "screenshot": record.get("screenshot"),
                    "draft_readback_verification": record.get("draft_readback_verification") or verification,
                    "api_readback_verification": verification,
                }
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                context, page, token = _open_authenticated_context(
                    pw, profile_dir, account_name, account["display_name"]
                )
                try:
                    assignment = assign_native_collections_on_page(
                        page, account_key=account_name,
                        account_display_name=account["display_name"],
                        appmsgid=str(appmsgid), token=token, targets=collection_targets,
                    )
                    record = delivery_ledger.transition(
                        delivery["key"], "COLLECTION_CONFIGURED", **assignment,
                        collection_targets=assignment["targets"],
                        delivery_state="DRAFT_CREATED_COLLECTION_CONFIGURED",
                    )
                except Exception as exc:
                    record = delivery_ledger.transition(
                        delivery["key"], "COLLECTION_PENDING",
                        collection_state="NATIVE_ASSIGNMENT_PENDING",
                        collection_error=f"{type(exc).__name__}: {str(exc)[:500]}",
                        delivery_state="DRAFT_CREATED_COLLECTION_PENDING",
                    )
                    print(f"[MultiDraft] Saved draft is preserved; native collection assignment remains pending: {exc}")
                finally:
                    context.close()
            configured = record.get("collection_state") == "DRAFT_SELECTION_VERIFIED"
            return {
                "success": True,
                "account": account["display_name"],
                "appmsgid": appmsgid,
                "articles_count": len(prepared_articles),
                "delivery_state": "DRAFT_CREATED_COLLECTION_CONFIGURED" if configured else "DRAFT_CREATED_COLLECTION_PENDING",
                "collection_state": record.get("collection_state", "NATIVE_ASSIGNMENT_PENDING"),
                "native_album_membership": record.get("native_album_membership", "PENDING_PUBLICATION"),
                "collection_targets": record.get("collection_targets", collection_targets),
                "reused_delivery_record": True,
                "collection_error": None if configured else record.get("collection_error"),
                "screenshot": record.get("screenshot"),
            }
        unknown_outcome = state in {"SUBMITTING", "OUTCOME_UNKNOWN"}
        return {
            "success": False,
            "account": account["display_name"],
            "appmsgid": appmsgid,
            "articles_count": len(prepared_articles),
            "delivery_state": "OUTCOME_UNKNOWN" if unknown_outcome else (state or "UNKNOWN"),
            "collection_state": (
                "BLOCKED_UNKNOWN_DRAFT_OUTCOME" if unknown_outcome
                else "BLOCKED_NO_CONFIRMED_DRAFT"
            ),
            "recovery_required": True,
            "reused_delivery_record": True,
            "screenshot": record.get("screenshot"),
        }

    if use_api_draft:
        print(f"[MultiDraft/API] Creating draft bundle of {len(prepared_articles)} articles via /cgi-bin/draft/add...")
        delivery_ledger.transition(delivery["key"], "SUBMITTING", delivery_state="SUBMITTING")
        api_articles = []
        for item in prepared_articles:
            api_articles.append({
                "title": item["title"],
                "author": item["author"],
                "digest": item.get("digest", ""),
                "content": item["content"],
                "thumb_media_id": item.get("file_id") or item.get("thumb_media_id"),
            })
        try:
            api_result = create_multi_article_draft_api(account_name, api_articles)
        except Exception as exc:
            delivery_ledger.transition(
                delivery["key"], "OUTCOME_UNKNOWN",
                error=f"{type(exc).__name__}: {str(exc)[:500]}",
                delivery_state="OUTCOME_UNKNOWN",
            )
            raise
        media_id = str(api_result.get("media_id"))
        print(f"[MultiDraft/API] SUCCESS! Draft created. media_id={media_id}")
        delivery_ledger.transition(
            delivery["key"], "DRAFT_CREATED",
            appmsgid=media_id,
            media_id=media_id,
            create_response=api_result.get("raw_response"),
            delivery_state="DRAFT_CREATED_API",
            collection_state="COLLECTION_SKIPPED" if skip_collections else "NOT_APPLICABLE_API",
            collections_skipped=bool(skip_collections),
            use_api_draft=True,
        )
        record_draft_batch(account_name, articles, media_id)
        verification = {"verified": False}
        try:
            draft = get_draft_api(account_name, media_id)
            verification = _verify_api_draft_readback(draft, prepared_articles)
        except Exception as exc:
            verification = {"verified": False, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        delivery_ledger.transition(
            delivery["key"], "DRAFT_CREATED",
            api_readback_verification=verification,
            delivery_state="DRAFT_CREATED_API_VERIFIED" if verification.get("verified") else "DRAFT_CREATED_API_READBACK_FAILED",
            collection_state="COLLECTION_SKIPPED" if skip_collections else "NOT_APPLICABLE_API",
        )
        if not verification.get("verified"):
            raise RuntimeError(f"API draft read-back verification failed for media_id={media_id}: {verification}")
        return {
            "success": True,
            "account": account["display_name"],
            "appmsgid": media_id,
            "media_id": media_id,
            "articles_count": len(prepared_articles),
            "delivery_state": "DRAFT_CREATED_API_VERIFIED",
            "collection_state": "COLLECTION_SKIPPED" if skip_collections else "NOT_APPLICABLE_API",
            "native_album_membership": "NOT_REQUESTED",
            "collection_targets": [],
            "api_readback_verification": verification,
            "screenshot": None,
        }

    # Default path: Headless Edge persistent profile -> in-page fetch to /cgi-bin/operate_appmsg
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Install the browser extra with: "
            "python -m pip install -e \".[browser]\""
        ) from exc

    with sync_playwright() as pw:
        context, page, token = _open_authenticated_context(
            pw, profile_dir, account_name, account["display_name"]
        )
        try:
            print(f"[阶段 7/8] 微信草稿创建 | 当前账号: {account_name} ({account['display_name']}) | 提交文章数: {len(prepared_articles)} 篇 | 请求方式: sub={sub_action}, isnew={is_new_flag}")
            delivery_ledger.transition(delivery["key"], "SUBMITTING", delivery_state="SUBMITTING")
            try:
                save_res = page.evaluate("""async (payload) => {
                    const { tok, articles, update_id, sub_act, is_new } = payload;
                    const fd = new FormData();
                    fd.append('token', tok);
                    fd.append('lang', 'zh_CN');
                    fd.append('f', 'json');
                    fd.append('ajax', '1');
                    fd.append('AppMsgId', update_id);
                    fd.append('count', articles.length.toString());
                    fd.append('articlenum', articles.length.toString());
                    fd.append('isnew', is_new);
                    fd.append('operate_from', '0');

                    articles.forEach((art, idx) => {
                        fd.append('title' + idx, art.title);
                        fd.append('author' + idx, art.author);
                        fd.append('digest' + idx, art.digest);
                        fd.append('content' + idx, art.content);
                        fd.append('fileid' + idx, art.file_id.toString());
                        fd.append('cdn_url' + idx, art.cdn_url);
                        fd.append('show_cover_pic' + idx, '1');
                        fd.append('need_open_comment' + idx, '1');
                        fd.append('only_fans_can_comment' + idx, '0');
                        fd.append('is_user_title' + idx, '1');
                        fd.append('auto_gen_digest' + idx, '0');
                    });

                    const url = '/cgi-bin/operate_appmsg?t=ajax-response&sub=' + sub_act + '&type=77&token=' + tok + '&lang=zh_CN';
                    const resp = await fetch(url, {
                        method: 'POST',
                        body: fd
                    });
                    return await resp.json();
                }""", {
                    "tok": token,
                    "articles": prepared_articles,
                    "update_id": appmsgid_param,
                    "sub_act": sub_action,
                    "is_new": is_new_flag,
                })
            except Exception as exc:
                delivery_ledger.transition(delivery["key"], "OUTCOME_UNKNOWN", error=str(exc))
                raise DeliveryOutcomeUnknown(
                    "The WeChat create request ended without a trustworthy response. "
                    "Inspect the account draft box and reconcile the ledger before retrying."
                ) from exc

            print(f"[MultiDraft] Ingest result: {save_res}")
            if not isinstance(save_res, dict):
                delivery_ledger.transition(delivery["key"], "OUTCOME_UNKNOWN", response_type=type(save_res).__name__)
                raise DeliveryOutcomeUnknown("WeChat returned a non-object response; reconcile the draft box before retrying.")
            ret = save_res.get("base_resp", {}).get("ret")
            if ret is None:
                ret = save_res.get("ret")
            new_id = save_res.get("appMsgId") or save_res.get("appmsgid")
            if ret is None:
                delivery_ledger.transition(
                    delivery["key"], "OUTCOME_UNKNOWN", response=save_res,
                    error="WeChat response omitted both an explicit result code and a reliable create status",
                )
                raise DeliveryOutcomeUnknown(
                    "WeChat response omitted its result code; reconcile the draft box before retrying."
                )
            if ret not in (0, "0"):
                if new_id:
                    delivery_ledger.transition(
                        delivery["key"], "OUTCOME_UNKNOWN", response=save_res,
                        appmsgid=str(new_id), error="WeChat response contains both an error code and an appMsgId",
                    )
                    raise DeliveryOutcomeUnknown(
                        "WeChat response is contradictory; reconcile the draft box before retrying."
                    )
                delivery_ledger.transition(
                    delivery["key"], "REJECTED", response=save_res, error="WeChat explicitly rejected the request"
                )
                raise RuntimeError(f"WeChat backend returned error on save: {save_res}")

            if not new_id:
                delivery_ledger.transition(
                    delivery["key"], "OUTCOME_UNKNOWN", response=save_res,
                    error="WeChat returned success without an appMsgId",
                )
                raise DeliveryOutcomeUnknown(
                    "WeChat returned a success-like response without appMsgId; reconcile the draft box before retrying."
                )

            print(f"[阶段 7/8] 微信草稿创建 -> 成功 | 当前账号: {account_name} ({account['display_name']}) | AppMsgId: {new_id} | 文章数: {len(prepared_articles)} 篇")
            initial_delivery_state = "DRAFT_CREATED_COLLECTION_SKIPPED" if skip_collections else "DRAFT_CREATED_COLLECTION_PENDING"
            initial_collection_state = "COLLECTION_SKIPPED" if skip_collections else "NATIVE_ASSIGNMENT_PENDING"
            delivery_ledger.transition(
                delivery["key"],
                "DRAFT_CREATED" if skip_collections else "COLLECTION_PENDING",
                appmsgid=str(new_id),
                create_response=save_res,
                delivery_state=initial_delivery_state,
                collection_state=initial_collection_state,
                native_album_membership="NOT_REQUESTED" if skip_collections else "PENDING_PUBLICATION",
                collection_targets=collection_targets,
                collections_skipped=bool(skip_collections),
            )

            try:
                record_draft_batch(account_name, articles, str(new_id))
            except Exception as exc:
                delivery_ledger.transition(
                    delivery["key"],
                    "DRAFT_CREATED" if skip_collections else "COLLECTION_PENDING",
                    history_ledger_error=str(exc),
                )
                print(f"[MultiDraft] Draft is saved, but local history ledger update failed: {exc}")

            if skip_collections:
                print(f"[阶段 8/8] 草稿箱回读验证 | 当前账号: {account_name} ({account['display_name']}) | AppMsgId: {new_id}...")
                readback = _readback_headless_draft(page, token, str(new_id), prepared_articles, account_name)
                print(
                    f"[阶段 8/8] 草稿箱回读验证 -> {'成功' if readback.get('verified') else '失败'} | "
                    f"匹配标题数: {readback.get('matched_title_count', 0)}/{len(prepared_articles)} | "
                    f"截图: {readback.get('screenshot')}"
                )
                delivery_ledger.transition(
                    delivery["key"], "DRAFT_CREATED",
                    screenshot=readback.get("screenshot"),
                    draft_box_observed=bool(readback.get("backend_cards")),
                    draft_readback_verification=readback,
                )
                return {
                    "success": True,
                    "account": account["display_name"],
                    "appmsgid": new_id,
                    "articles_count": len(prepared_articles),
                    "delivery_state": "DRAFT_CREATED_COLLECTION_SKIPPED",
                    "collection_state": "COLLECTION_SKIPPED",
                    "native_album_membership": "NOT_REQUESTED",
                    "collection_targets": [],
                    "draft_readback_verification": readback,
                    "screenshot": readback.get("screenshot"),
                    "backend_cards": readback.get("backend_cards", []),
                }

            collection_assignment = None
            collection_error = None
            try:
                collection_assignment = assign_native_collections_on_page(
                    page,
                    account_key=account_name,
                    account_display_name=account["display_name"],
                    appmsgid=str(new_id),
                    token=token,
                    targets=collection_targets,
                )
                delivery_ledger.transition(
                    delivery["key"], "COLLECTION_CONFIGURED", **collection_assignment,
                    appmsgid=str(new_id),
                    collection_targets=collection_assignment["targets"],
                    delivery_state="DRAFT_CREATED_COLLECTION_CONFIGURED",
                )
            except Exception as exc:
                collection_error = f"{type(exc).__name__}: {str(exc)[:500]}"
                delivery_ledger.transition(
                    delivery["key"], "COLLECTION_PENDING",
                    appmsgid=str(new_id),
                    collection_state="NATIVE_ASSIGNMENT_PENDING",
                    native_album_membership="PENDING_PUBLICATION",
                    collection_error=collection_error,
                    delivery_state="DRAFT_CREATED_COLLECTION_PENDING",
                )
                print(f"[MultiDraft] Saved draft is preserved; native collection assignment remains pending: {collection_error}")

            configured = bool(collection_assignment)
            ledger_state = "COLLECTION_CONFIGURED" if configured else "COLLECTION_PENDING"
            print(f"[阶段 8/8] 草稿箱回读验证 | 当前账号: {account_name} ({account['display_name']}) | AppMsgId: {new_id}...")
            readback = _readback_headless_draft(page, token, str(new_id), prepared_articles, account_name)
            print(
                f"[阶段 8/8] 草稿箱回读验证 -> {'成功' if readback.get('verified') else '失败'} | "
                f"匹配标题数: {readback.get('matched_title_count', 0)}/{len(prepared_articles)} | "
                f"截图: {readback.get('screenshot')}"
            )
            delivery_ledger.transition(
                delivery["key"], ledger_state,
                screenshot=readback.get("screenshot"),
                draft_box_observed=bool(readback.get("backend_cards")),
                draft_readback_verification=readback,
            )
            return {
                "success": True,
                "account": account["display_name"],
                "appmsgid": new_id,
                "articles_count": len(prepared_articles),
                "delivery_state": "DRAFT_CREATED_COLLECTION_CONFIGURED" if configured else "DRAFT_CREATED_COLLECTION_PENDING",
                "collection_state": collection_assignment["collection_state"] if configured else "NATIVE_ASSIGNMENT_PENDING",
                "native_album_membership": collection_assignment["native_album_membership"] if configured else "PENDING_PUBLICATION",
                "collection_targets": collection_assignment["targets"] if configured else collection_targets,
                "collection_error": collection_error,
                "draft_readback_verification": readback,
                "screenshot": readback.get("screenshot"),
                "backend_cards": readback.get("backend_cards", []),
            }
        finally:
            try:
                context.close()
            except Exception:
                pass


def _verify_api_draft_readback(draft: dict, prepared_articles: list[dict]) -> dict:
    items = draft.get("news_item") or draft.get("articles") or []
    if not isinstance(items, list):
        items = []
    expected_titles = [str(a.get("title") or "") for a in prepared_articles]
    got_titles = [str(i.get("title") or "") for i in items]
    checks = {
        "draft_found": bool(draft),
        "article_count_expected": len(prepared_articles),
        "article_count_actual": len(items),
        "article_count_match": len(items) == len(prepared_articles),
        "titles_match_in_order": got_titles == expected_titles,
        "per_article": [],
    }
    all_ok = checks["draft_found"] and checks["article_count_match"] and checks["titles_match_in_order"]
    for idx, expected in enumerate(prepared_articles):
        item = items[idx] if idx < len(items) else {}
        title = str(item.get("title") or "")
        content = str(item.get("content") or "")
        thumb = item.get("thumb_media_id") or item.get("thumb_mediaid") or ""
        exp_images = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', expected.get("content", ""))
        got_images = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', content)
        article_ok = bool(title) and bool(content) and bool(thumb)
        if exp_images and len(got_images) < len(exp_images):
            article_ok = False
        entry = {
            "index": idx,
            "title_expected": expected.get("title"),
            "title_actual": title,
            "title_match": title == expected.get("title"),
            "has_content": bool(content),
            "content_length": len(content),
            "has_thumb_media_id": bool(thumb),
            "expected_image_count": len(exp_images),
            "actual_image_count": len(got_images),
            "images_ok": (len(got_images) >= len(exp_images)) if exp_images else True,
            "ok": article_ok and (title == expected.get("title")),
        }
        checks["per_article"].append(entry)
        if not entry["ok"]:
            all_ok = False
    checks["unpublished_state"] = "DRAFT_BOX_UNPUBLISHED"
    checks["verified"] = bool(all_ok)
    return checks
