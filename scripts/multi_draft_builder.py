"""Multi-Article Bundle Draft Builder
Directly ingests 1 Header + 3 Secondary articles (total 4) into WeChat Official Account draft box
via authenticated browser context session and native in-page WeChat API bridge.
Zero DOM click fragility, 100% reliable multi-article bundling.
"""
from __future__ import annotations
import sys
import os
import json
import re
from pathlib import Path
from playwright.sync_api import sync_playwright
from scripts.dedup_checker import check_duplicate, record_draft_batch
from scripts.collections import ensure_publication_footer
from scripts.literature_typesetter import auto_repair_and_verify_grounding, check_numerical_consistency
from scripts.render_wechat import render

def build_multi_article_draft(account_name: str, articles: list[dict], update_appmsgid: Optional[str | int] = None) -> dict:
    """Builds and saves a multi-article bundle (up to 8, standard 4) into the specified account."""
    accounts_file = Path("config/accounts.json")
    if not accounts_file.exists():
        raise FileNotFoundError("config/accounts.json not found")
        
    with open(accounts_file, "r", encoding="utf-8") as f:
        acc_config = json.load(f)
        
    accounts_dict = acc_config.get("accounts", acc_config)
    if account_name not in accounts_dict:
        raise ValueError(f"Account {account_name} not found in config/accounts.json")
        
    account = accounts_dict[account_name]
    profile_dir = Path(account["profile_dir"])
    
    print(f"\n[MultiDraft] Starting multi-article draft creation for 【{account['display_name']}】...")
    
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
        page.wait_for_timeout(3000)
        
        m = re.search(r"token=(\d+)", page.url)
        if not m:
            context.close()
            raise RuntimeError(f"Session expired or failed to find token for {account_name}. Please re-authenticate.")
        token = m.group(1)
        print("[MultiDraft] Account session verified.")

        # 1. Enforce Explicit Cover Invariant & Paper Figure Quarantine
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
                bundle_path = art.get("bundle_path")
                md_body = art.get("md_body", "")
                bundle_obj = None
                if bundle_path and Path(bundle_path).exists():
                    bundle_obj = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
                    if md_body:
                        repaired_md = auto_repair_and_verify_grounding(
                            bundle_obj,
                            md_body,
                            fig_cdn_map=art.get("figures_cdn_map"),
                        )
                        if repaired_md != md_body:
                            art["md_body"] = repaired_md
                            art_content = render(
                                repaired_md,
                                metadata={
                                    "account_key": account_name,
                                    "pillar_id": art.get("pillar_id") or "scientific_agents",
                                },
                            )
                        check_numerical_consistency(bundle_obj, repaired_md)

                in_article_figs = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', art_content)
                if len(in_article_figs) < 2:
                    raise AssertionError(
                        f"[ACADEMIC INTEGRITY VIOLATION] Slot {idx+1} '{art_title}' is marked as '论文精读' "
                        f"but only contains {len(in_article_figs)} in-article figures!\n"
                        f"MANDATORY REQUIREMENT: Every literature review article MUST strictly execute Stage 1 (PDF acquisition), "
                        f"Stage 2 (native PyMuPDF figure extraction), and Stage 3 (figure CDN upload + faithful translation typesetting). "
                        f"Pure-text shortcuts or omitting figures is strictly prohibited by specification!"
                    )
                if bundle_obj is not None:
                    expected_fig_cnt = len(bundle_obj.get("figures", []))
                    if len(in_article_figs) != expected_fig_cnt:
                        raise AssertionError(
                            f"[FIGURE COUNT MISMATCH] Slot {idx+1} HTML contains {len(in_article_figs)} <img> tags, "
                            f"but Stage 2 bundle has {expected_fig_cnt} figures!"
                        )

            # Hard Security Assertion 3: Anti-Duplicate & Zero Historical Data Reuse Gate!
            pillar_id = str(art.get("pillar_id") or "").strip()
            if not pillar_id:
                raise ValueError(
                    f"Slot {idx+1} is missing pillar_id. Set it to one of the seven configured collection IDs; "
                    "the publisher will not guess a category."
                )
            content_html, _ = ensure_publication_footer(art_content, account_name, pillar_id)
            art_for_dedup = {**art, "html_body": content_html}
            dedup_ignore_id = None if art.get("strict_zero_reuse", False) else update_appmsgid
            is_dup, dup_reason = check_duplicate(art_for_dedup, account_name, ignore_appmsgid=dedup_ignore_id)
            if is_dup:
                raise AssertionError(
                    f"[DUPLICATE / HISTORICAL DATA REUSE VIOLATION] Slot {idx+1} '{art_title}' rejected by deduplication engine:\n{dup_reason}"
                )

            prepared_articles.append({
                "title": art.get("title", f"文章 {idx+1}"),
                "author": art.get("author", account["display_name"]),
                "digest": art.get("digest", "")[:120],
                "content": content_html,
                "file_id": fid,
                "cdn_url": cdn
            })

        # 2. Native Multi-Article POST via in-page session
        print(f"[MultiDraft] Injecting bundle of {len(prepared_articles)} articles into WeChat backend...")
        save_res = page.evaluate("""async (payload) => {
            const { tok, articles, update_id } = payload;
            const fd = new FormData();
            fd.append('token', tok);
            fd.append('lang', 'zh_CN');
            fd.append('f', 'json');
            fd.append('ajax', '1');
            fd.append('AppMsgId', update_id ? update_id.toString() : '');
            fd.append('count', articles.length.toString());
            fd.append('articlenum', articles.length.toString());
            fd.append('isnew', update_id ? '0' : '1');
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

            const sub_act = update_id ? 'update' : 'create';
            const url = '/cgi-bin/operate_appmsg?t=ajax-response&sub=' + sub_act + '&type=77&token=' + tok + '&lang=zh_CN';
            const resp = await fetch(url, {
                method: 'POST',
                body: fd
            });
            return await resp.json();
        }""", {"tok": token, "articles": prepared_articles, "update_id": update_appmsgid})

        print(f"[MultiDraft] Ingest result: {save_res}")
        if save_res.get("base_resp", {}).get("ret") != 0 and save_res.get("ret") != "0":
            context.close()
            raise RuntimeError(f"WeChat backend returned error on save: {save_res}")

        appmsgid = save_res.get("appMsgId")
        if appmsgid:
            record_draft_batch(account_name, articles, appmsgid)

        # 3. Navigate to draft box and capture verification screenshot
        list_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
        page.goto(list_url, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)

        shot_dest = Path(f"C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/{account_name}_multi_draft_verified.png")
        page.screenshot(path=str(shot_dest))
        print(f"[MultiDraft] Multi-article draft card screenshot saved: {shot_dest}")

        cards_summary = page.evaluate("""() => {
            return Array.from(document.querySelectorAll('.appmsg-card, .weui-desktop-card, .appmsg_card_wrp')).map(c => c.innerText.trim());
        }""")

        context.close()
        return {
            "success": True,
            "account": account["display_name"],
            "appmsgid": appmsgid,
            "articles_count": len(prepared_articles),
            "screenshot": str(shot_dest),
            "backend_cards": cards_summary
        }

if __name__ == "__main__":
    print("Multi-article draft builder loaded.")
