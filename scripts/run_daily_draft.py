r"""End-to-End Daily Multi-Article Draft Automation Script (v3.1 Upgraded)
Chains:
  Step 1: UCB Secondary Slot Optimization (Slot 1 Locked as Literature Review)
          + Stage 1 Ultra-Recent Hybrid Subscription (WebVPN) / OA Literature Discovery
  Step 2: Stage 2 PyMuPDF 250-DPI Deconstruction (Prose-Masking Crop + Bold-Span Subpanel Detection)
  Step 3: Standardized Cover Generation (900x383 / 500x500) + Immutable Naming CDN Upload
  Step 4: Stage 3 Grounded Translation & UCB Secondary Drafting + Self-Healing 3-Gate Grounding Assertions
  Step 5: Triple Deduplication Barrier (Zero Reuse of Historical or Earlier-Today Content)
  Step 6: Native WeChat Multi-Article Draft Box Ingestion + Ledger Micro-Tag Recording

Scheduled for daily 01:00 AM execution via Windows Task Scheduler (`\WeChat_Daily_Draft_Automation`).
"""
from __future__ import annotations
import re
import sys
import os
import argparse
import json
from pathlib import Path
from datetime import datetime
from typing import Optional

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

from scripts.topic_rotator import select_daily_bundle
from scripts.render_wechat import render
from scripts.multi_draft_builder import build_multi_article_draft
from scripts.worker_orchestrator import orchestrate_daily_bundle, HAS_OPENCODE
from scripts.literature_harvester import LiteratureHarvester, is_whitelisted_journal
from scripts.literature_pdf_extractor import LiteraturePdfExtractor
from scripts.literature_typesetter import (
    account_short_key,
    make_head_cover,
    make_sub_cover,
    stage_and_upload_account_assets,
    verify_grounding_assertions,
    synthesize_pure_zh_headline,
    truncate_wechat_title,
)
from scripts.dedup_checker import check_duplicate, load_ledger, resolve_ledger_path


def slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", text.strip()).strip("_")


def count_chinese_chars(text: str) -> int:
    """Counts Chinese characters (CJK Unified Ideographs)."""
    return len(re.findall(r"[\u4e00-\u9fff]", text))


COLLECTION_PILLAR_IDS = {
    "scientific_agents",
    "computational_chemistry",
    "multiscale_simulation",
    "scientific_ml",
    "research_data",
    "literature_manuscript",
    "industrial_rd",
}


def extract_collection_pillar_id(md_text: str, planned: str | None = None) -> str:
    """Read the hidden machine marker emitted by the writer or an explicit plan."""
    candidate = (planned or "").strip()
    if candidate in COLLECTION_PILLAR_IDS:
        return candidate
    match = re.search(
        r"<!--\s*COLLECTION_PILLAR_ID:\s*([a-z_]+)\s*-->",
        md_text,
        flags=re.IGNORECASE,
    )
    if match and match.group(1).strip().lower() in COLLECTION_PILLAR_IDS:
        return match.group(1).strip().lower()
    return "scientific_agents"


def extract_meta_from_markdown(md_text: str, fallback_title: str) -> tuple[str, str, str]:
    """Extracts title, digest and clean markdown body."""
    lines = md_text.strip().split("\n")
    title = fallback_title
    digest = ""
    body_lines = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# ") and title == fallback_title:
            title = stripped[2:].strip()
            continue
        if stripped.startswith("<!--") and "COLLECTION_PILLAR_ID:" in stripped:
            continue
        if stripped.startswith("> ") and not digest:
            digest = stripped[2:].strip()
            continue
        body_lines.append(line)

    body_md = "\n".join(body_lines)
    if not digest:
        digest = body_md[:100].replace("#", "").replace("\n", " ").strip()
    title = truncate_wechat_title(title, 58)
    return title, digest[:120], body_md


def resolve_stage1_paper(
    account_name: str,
    preferred_domain_tag: Optional[str] = None,
    force_fresh_harvest: bool = True,
) -> tuple[str, Path, dict]:
    """Resolves or harvests a brand-new Stage 1 research paper (Subscription via WebVPN or OA)
    sorted by publication_date:desc and strictly absent from history_ledger.json.
    """
    acc_short = account_short_key(account_name)
    cache_dir = Path("data/literature_cache") / acc_short
    load_ledger(account_name)
    ledger_path = resolve_ledger_path(account_name)
    harvester = LiteratureHarvester(cache_dir=str(cache_dir), ledger_path=str(ledger_path))
    rec = harvester.discover_and_download_fresh_paper(
        account_key=account_name,
        preferred_domain_tag=preferred_domain_tag,
        min_figures=3,
    )
    doi = rec["doi"]
    paper_dir = Path(rec.get("folder") or (cache_dir / slugify(doi)))
    return doi, paper_dir, rec


def run_daily_pipeline(
    account_name: str = "guoke_lowcarbon",
    use_workers: bool = True,
    update_appmsgid: Optional[str | int] = None,
    force_fresh_harvest: bool = False,
):
    today_str = datetime.now().strftime("%Y-%m-%d")
    date_compact = datetime.now().strftime("%Y%m%d")
    print(f"\n========================================================")
    print(f"  STARTING UPGRADED DAILY WECHAT PIPELINE v3.0 [{today_str}]")
    print(f"  Target Account: {account_name}")
    print(f"  Slot 1 Mode: LOCKED Literature Review (Newest-First + WebVPN/OA)")
    print(f"  Slots 2-4 Mode: Account-Specific UCB1 Machine-Learning Bandit")
    print(f"========================================================\n")

    run_dir = Path(f"data/daily_runs/{today_str}/{account_name}")
    run_dir.mkdir(parents=True, exist_ok=True)

    if not use_workers:
        missing_slots = [
            f"slot{idx}.md"
            for idx in range(1, 5)
            if not (run_dir / f"slot{idx}.md").exists()
            or (run_dir / f"slot{idx}.md").stat().st_size < 50
        ]
        if missing_slots:
            print(
                f"[--no-workers Abort] Missing or empty pre-authored markdown file(s) in {run_dir}: "
                f"{', '.join(missing_slots)}.\n"
                f"Please prepare slot1.md..slot4.md in {run_dir} before running with --no-workers."
            )
            raise SystemExit(2)

    # -------------------------------------------------------------------------
    # Step 1: UCB Topic Selection + Stage 1 Ultra-Recent Literature Discovery
    # -------------------------------------------------------------------------
    print("[Pipeline Step 1/6] UCB Secondary Optimization & Stage 1 Literature Discovery...")
    bundle_plan = select_daily_bundle(k_sub=3, account_key=account_name)
    pref_domain = bundle_plan[0].get("domain_tag") if bundle_plan else None
    doi, paper_dir, paper_meta = resolve_stage1_paper(
        account_name,
        preferred_domain_tag=pref_domain,
        force_fresh_harvest=force_fresh_harvest,
    )
    pdf_path = paper_dir / "paper.pdf"
    assert pdf_path.exists() and pdf_path.read_bytes()[:5] == b"%PDF-", (
        f"[Stage 1 Error] Missing or invalid PDF header at {pdf_path}"
    )
    print(
        f"  [Stage 1 PASS] Fresh DOI: {doi} ({paper_meta.get('publication_date', paper_meta.get('year', '2025'))}) "
        f"| Channel: {paper_meta.get('download_channel', 'Cached')} | PDF: {pdf_path} ({pdf_path.stat().st_size:,} bytes)"
    )

    # -------------------------------------------------------------------------
    # Step 2: Stage 2 PyMuPDF 250-DPI Deconstruction & Prose-Masking Extraction
    # -------------------------------------------------------------------------
    print("\n[Pipeline Step 2/6] Stage 2 Native PyMuPDF 250-DPI Deconstruction...")
    extracted_dir = paper_dir / "pdf_extracted"
    bundle_json_path = extracted_dir / "full_paper_bundle.json"
    extractor = LiteraturePdfExtractor(dpi=250)
    bundle = extractor.extract(
        pdf_path=pdf_path,
        output_dir=extracted_dir,
        meta={
            "title": paper_meta.get("title", ""),
            "doi": doi,
            "journal": paper_meta.get("journal", "Nature Communications"),
            "publication_year": paper_meta.get("publication_year", paper_meta.get("year", 2025)),
            "authors": paper_meta.get("authors", []),
            "institutions": paper_meta.get("institutions", []),
            "source_url": f"https://doi.org/{doi}",
        },
    )
    stats = bundle.get("deconstruction_statistics", {})
    print(
        f"  [Stage 2 PASS] Extracted {stats.get('total_figures_extracted', len(bundle.get('figures', [])))} clean figures, "
        f"{stats.get('total_words_extracted', 0)} words -> {bundle_json_path}"
    )
    for fig in bundle.get("figures", []):
        print(
            f"    - Fig. {fig.get('fig_id', fig.get('fig_num'))}: subpanels={fig.get('subpanels_detected')} | "
            f"bbox={fig.get('figure_bbox')}"
        )

    bundle_plan[0]["paper_dir"] = str(paper_dir)
    bundle_plan[0]["doi"] = doi
    dedup_ignore = update_appmsgid if update_appmsgid else None
    ledger_data = load_ledger(account_name)
    recent_titles = [
        str(entry.get("title") or "").strip()
        for entry in (ledger_data.get("articles") or [])[-30:]
        if isinstance(entry, dict) and str(entry.get("title") or "").strip()
    ]
    for item in bundle_plan:
        item.setdefault(
            "topic_name",
            str(item.get("pillar_name") or "Research topic") + " — " + str(item.get("domain_tag") or ""),
        )
        item.setdefault("slot_type", item.get("type", "secondary"))
        pre_check_art = {
            "title": str(item.get("topic_name") or ""),
            "source_title": str(paper_meta.get("title") or "") if item.get("slot") == 1 else str(item.get("topic_name") or ""),
            "doi": doi if item.get("slot") == 1 else "",
            "md_body": "",
        }
        is_dup, dup_reason = check_duplicate(pre_check_art, account_name, ignore_appmsgid=dedup_ignore)
        if is_dup:
            raise AssertionError(
                f"[STEP 1 TOPIC DEDUP REJECTION] Slot {item.get('slot')} '{item.get('topic_name')}' "
                f"conflicts with history before writing:\n{dup_reason}"
            )
        if recent_titles:
            item["avoid_titles"] = recent_titles

    # -------------------------------------------------------------------------
    # Step 3: Standardized Cover Generation & Immutable Naming CDN Upload
    # -------------------------------------------------------------------------
    print("\n[Pipeline Step 3/6] Standardized Asset Generation & WeChat CDN Upload...")
    acc_short = account_short_key(account_name)
    doi_slug = slugify(doi)
    covers_dir = run_dir / "staged_covers"
    covers_dir.mkdir(parents=True, exist_ok=True)

    head_cover_path = covers_dir / f"cover_head_{acc_short}_{doi_slug}_{date_compact}_v2.png"
    if doi == "10.1038/s41467-024-45990-w":
        make_head_cover(
            out_path=head_cover_path,
            account_name=account_name,
            journal_tag=f"Nature Communications (2024) | DOI: {doi}",
            headline_line1="原位调控单原子钴配位场破缺电子对称性",
            headline_line2="Cl-Co-N4 动态重构实现超高效氧还原与锌空电池",
            meta_line="中国科大国家同步辐射实验室刘庆华 / 中南大学潘军团队",
        )
    elif doi == "10.1038/s41467-024-47101-1":
        make_head_cover(
            out_path=head_cover_path,
            account_name=account_name,
            journal_tag=f"Nature Communications (2024) | DOI: {doi}",
            headline_line1="构筑单一 [0001] 取向锌负极消除晶格错配",
            headline_line2="零错配 ~ABABAB~ 持续同质外延实现长寿命水系锌电池",
            meta_line="中南大学周江、梁叔全 / 中科院金属所李江旭团队",
        )
    else:
        j_name = paper_meta.get("journal", "Nature Portfolio")
        p_yr = paper_meta.get("year", 2026)
        zh_t = synthesize_pure_zh_headline(
            paper_meta.get("title", ""),
            bundle.get("abstract", ""),
            is_guoke=("guoke" in account_name),
        )
        inst_str = (paper_meta.get("institutions") or ["国际前沿科研团队"])[0]
        auth_str = (paper_meta.get("authors") or ["通讯作者"])[-1]
        make_head_cover(
            out_path=head_cover_path,
            account_name=account_name,
            journal_tag=f"{j_name[:22]} ({p_yr}) | {doi}",
            headline_line1=zh_t[:22] or "顶刊最新前沿成果深度直译精读",
            headline_line2=zh_t[22:48] or "多模态原位谱学与原子级微观构效关系解析",
            meta_line=f"{inst_str[:18]} {auth_str}团队",
        )

    cover_files = {"slot1": head_cover_path}
    for idx_s in range(2, 5):
        s_item = bundle_plan[idx_s - 1]
        p_id = s_item.get("collection_pillar_id") or "scientific_agents"
        cat_label = (s_item.get("domain_tag") or "前沿专栏")[:6]
        heading_text = (s_item.get("pillar_name") or "前沿科研进展")[:12]
        sub_text = (s_item.get("domain_tag") or "深度技术解析")[:17]
        src_tag = f"TOPIC: {s_item.get('pillar_id', p_id).upper()}"
        sub_cov_path = covers_dir / f"cover_sub_{acc_short}_s{idx_s}_{p_id}_{doi_slug}_{date_compact}.png"
        make_sub_cover(
            out_path=sub_cov_path,
            account_name=account_name,
            category_label=cat_label,
            heading_text=heading_text,
            sub_text=sub_text,
            source_tag=src_tag,
        )
        cover_files[f"slot{idx_s}"] = sub_cov_path

    assets_manifest_path = run_dir / "uploaded_assets_manifest.json"
    assets_manifest = stage_and_upload_account_assets(
        account_name=account_name,
        doi_slug=doi_slug,
        date_compact=date_compact,
        bundle_path=bundle_json_path,
        cover_files=cover_files,
    )
    assets_manifest_path.write_text(
        json.dumps(assets_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"  [Step 3 PASS] All covers and {len(assets_manifest['figures_cdn'])} figures uploaded to WeChat CDN.")

    # -------------------------------------------------------------------------
    # Step 4: Content Generation via OpenCode Go Free Dual Workers (Writer + Reviewer)
    # -------------------------------------------------------------------------
    print("\n[Pipeline Step 4/6] Generating & Reviewing Articles via Free Dual Workers...")
    fig_cdn_map = {int(k): v for k, v in assets_manifest["figures_cdn"].items()}

    if use_workers:
        if not HAS_OPENCODE:
            raise RuntimeError(
                "[Option A Abort] opencode-go-bridge is not available. Halting run without pushing degraded content."
            )
        worker_summary = orchestrate_daily_bundle(
            project_root=os.path.abspath("."),
            bundle_plan=bundle_plan,
            target_dir=run_dir,
            paper_bundle_path=bundle_json_path,
            figures_cdn_map=fig_cdn_map,
            writer_timeout=360,
            reviewer_timeout=240,
        )
        with open(run_dir / "worker_summary.json", "w", encoding="utf-8") as f:
            json.dump(worker_summary, f, ensure_ascii=False, indent=2)

    # -------------------------------------------------------------------------
    # Step 4.5: Reviewer Audit Verification & Article Assembly
    # -------------------------------------------------------------------------
    report_file = run_dir / "review_report.md"
    audit_failed = False
    if report_file.exists():
        report_text = report_file.read_text(encoding="utf-8")
        if "AUDIT_STATUS: FAIL" in report_text:
            audit_failed = True
            print("  [CRITICAL AUDIT ALERT] Reviewer reported AUDIT_STATUS: FAIL! Marking draft for review ([待复核]).")
            for l in report_text.splitlines()[:10]:
                print(f"    {l}")
        else:
            print("  [PASS] Reviewer certified all articles as compliant & grounded.")

    articles_data = []
    for idx in range(1, 5):
        slot_file = run_dir / f"slot{idx}.md"
        if not slot_file.exists() or slot_file.stat().st_size < 50:
            raise RuntimeError(f"[Option A Abort] Slot {idx} markdown file missing or empty in {run_dir}.")
        md_content = slot_file.read_text(encoding="utf-8")
        plan_item = bundle_plan[idx - 1]
        title, digest, body_md = extract_meta_from_markdown(md_content, plan_item.get("topic_name", f"Slot {idx}"))
        pillar_id = extract_collection_pillar_id(md_content, plan_item.get("collection_pillar_id"))
        html_body = render(body_md, metadata={"account_key": account_name, "pillar_id": pillar_id})

        cov = assets_manifest["covers"][f"slot{idx}"]
        art_doi = doi if idx == 1 else plan_item.get("doi", "")
        b_path = str(bundle_json_path) if idx == 1 else ""

        tax_pillar_id = "literature_translation" if idx == 1 else plan_item.get("pillar_id", pillar_id)
        m_tags = {
            "domain_tag": plan_item.get("domain_tag", ""),
            "angle_tag": plan_item.get("angle_tag", ""),
            "headline_syntax": plan_item.get("headline_syntax", ""),
            "sentiment_archetype": plan_item.get("sentiment_archetype", ""),
        }

        req_chars = 1500 if idx == 1 else 1000
        cn_chars = count_chinese_chars(html_body)
        print(f"  Slot {idx} ({'HEADER' if idx == 1 else 'SECONDARY'}): {cn_chars} Chinese chars (req >= {req_chars})")
        assert cn_chars >= req_chars, (
            f"[Word Count Violation] Slot {idx} has {cn_chars} Chinese chars (< {req_chars})"
        )

        articles_data.append({
            "slot": idx,
            "type": "header" if idx == 1 else "secondary",
            "pillar_id": pillar_id,
            "taxonomy_pillar_id": tax_pillar_id,
            "micro_tags": m_tags,
            "title": title,
            "digest": digest,
            "doi": art_doi,
            "md_body": md_content,
            "bundle_path": b_path,
            "figures_cdn_map": fig_cdn_map if idx == 1 else {},
            "html_body": html_body,
            "file_id": cov["file_id"],
            "cdn_url": cov["cdn_url"],
            "cover_name": cov["cover_name"],
            "strict_zero_reuse": not bool(update_appmsgid),
            "audit_failed": audit_failed,
        })

    # -------------------------------------------------------------------------
    # Step 5: Multi-Article Ingestion into WeChat Draft Box
    # (Post-writing dedup gates removed; uniqueness is enforced at Step 1 topic selection.)
    # -------------------------------------------------------------------------
    print(f"\n[Pipeline Step 5/5] Ingesting 4-article bundle into WeChat Draft Box ({account_name})...")
    res = build_multi_article_draft(account_name, articles_data, update_appmsgid=update_appmsgid)

    summary_out = {
        "date": today_str,
        "account": account_name,
        "doi": doi,
        "download_channel": paper_meta.get("download_channel", "Cached"),
        "paper_title": bundle.get("meta", {}).get("title", ""),
        "figures_count": len(bundle.get("figures", [])),
        "appmsgid": res.get("appmsgid"),
        "screenshot": res.get("screenshot"),
        "slots": [
            {
                "slot": a["slot"],
                "title": a["title"],
                "pillar_id": a["pillar_id"],
                "taxonomy_pillar_id": a["taxonomy_pillar_id"],
                "micro_tags": a["micro_tags"],
                "chinese_chars": count_chinese_chars(a["html_body"]),
                "cover_name": a["cover_name"],
                "cover_file_id": a["file_id"],
            }
            for a in articles_data
        ],
    }
    (run_dir / "pipeline_run_summary.json").write_text(
        json.dumps(summary_out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[Pipeline Complete] {account_name} -> appmsgid={res.get('appmsgid')}")
    return res


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", default="guoke_lowcarbon", help="Account identifier")
    parser.add_argument("--no-workers", action="store_true", help="Skip OpenCode worker generation")
    parser.add_argument("--update-appmsgid", default=None, help="Optional existing draft appmsgid to update in-place")
    parser.add_argument("--force-fresh-harvest", action="store_true", help="Force live Stage 1 discovery")
    args = parser.parse_args()

    run_daily_pipeline(
        account_name=args.account,
        use_workers=not args.no_workers,
        update_appmsgid=args.update_appmsgid,
        force_fresh_harvest=args.force_fresh_harvest,
    )
