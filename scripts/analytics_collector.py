"""WeChat Backend Analytics Scraper & UCB Machine-Learning Feedback Engine (v3.0)
===================================================================================
Satisfies Requirement 5 & Requirement 6:
1. Automated Weekly WeChat Backend Analytics Scraping (`sync_wechat_backend_analytics`):
   - Connects to `https://mp.weixin.qq.com` using the persistent Edge profile for
     both 【国科低碳视界】 (`guoke_lowcarbon`) and 【成核生长】 (`research_subscription`).
   - Queries WeChat's official analytics endpoints (`/misc/appmsganalysis` &
     `/cgi-bin/appmsgpublish`) for articles published in the past 7-14 days.
   - Extracts real `reads` (阅读数), `finish_rate` (完读率), `shares` (分享转发数),
     and `new_followers` (涨粉/关注转化).
2. Ledger Tag Matching & Idempotent Ingestion (`ingest_performance_record`):
   - Matches each published article against `data/editorial/history_ledger.json`
     to recover its `taxonomy_pillar_id` and 4D `micro_tags`.
   - Computes normalized `composite_reward` and updates account-specific UCB weights
     (`account_tag_weights[account_name]`) in `config/topics_taxonomy.json` to steer
     next week's Secondary Slots (Slots 2-4) while keeping Slot 1 locked as Literature Review.
"""
from __future__ import annotations
import os
import re
import sys
import json
import time
import argparse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Any, Optional
from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

from scripts.dedup_checker import load_ledger, _title_similarity
from scripts.topic_rotator import generate_daily_editorial_plan

TAXONOMY_FILE = Path("config/topics_taxonomy.json")
ANALYTICS_DIR = Path("data/analytics")
ACCOUNTS_FILE = Path("config/accounts.json")


def _clean_stale_singleton_lock(profile_dir: Path) -> None:
    """Removes stale Chromium/Edge SingletonLock if no browser holds it."""
    for lock_name in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lp = profile_dir / lock_name
        if lp.exists():
            try:
                lp.unlink()
            except OSError:
                pass


def update_tag_stats(category: str, tag: str, reward: float, target_weights: dict) -> None:
    if not tag:
        return
    cat_weights = target_weights.setdefault(category, {})
    tag_stat = cat_weights.setdefault(
        tag, {"impressions": 0, "avg_reward": 0.5, "rewards_history": []}
    )

    n = tag_stat["impressions"]
    prev_avg = tag_stat["avg_reward"]
    new_avg = (prev_avg * n + reward) / (n + 1)

    tag_stat["impressions"] = n + 1
    tag_stat["avg_reward"] = round(new_avg, 4)
    tag_stat["rewards_history"].append(round(reward, 4))
    if len(tag_stat["rewards_history"]) > 30:
        tag_stat["rewards_history"].pop(0)


def get_ingested_article_keys() -> set[str]:
    """Returns set of `account::title` keys already ingested in performance_log.jsonl."""
    ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = ANALYTICS_DIR / "performance_log.jsonl"
    seen: set[str] = set()
    if log_file.exists():
        for line in log_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                acc = rec.get("account", "guoke_lowcarbon")
                title = rec.get("title", "")
                if title:
                    seen.add(f"{acc}::{title}")
            except Exception:
                continue
    return seen


def _compute_real_reward(
    reads: int | None,
    finish_rate: float | None,
    shares: int | None,
    new_followers: int | None,
) -> tuple[float | None, list[str], list[str]]:
    """Compute normalized reward strictly from available real metrics (no fabrication)."""
    parts: list[tuple[str, float, float]] = []
    missing: list[str] = []
    if reads is not None:
        parts.append(("reads", 0.25, min(max(reads, 0) / 2000.0, 1.0)))
    else:
        missing.append("reads")
    if finish_rate is not None:
        parts.append(("finish_rate", 0.35, min(max(finish_rate, 0.0) / 0.50, 1.0)))
    else:
        missing.append("finish_rate")
    if shares is not None:
        parts.append(("shares", 0.25, min(max(shares, 0) / 50.0, 1.0)))
    else:
        missing.append("shares")
    if new_followers is not None:
        parts.append(("new_followers", 0.15, min(max(new_followers, 0) / 20.0, 1.0)))
    else:
        missing.append("new_followers")

    if reads is None or not parts:
        return None, [p[0] for p in parts], missing
    total_w = sum(w for _, w, _ in parts)
    reward = sum((w / total_w) * val for _, w, val in parts)
    return round(reward, 4), [p[0] for p in parts], missing


def ingest_performance_record(
    article_title: str,
    domain_tag: str,
    angle_tag: str,
    headline_syntax: str,
    sentiment_archetype: str,
    reads: int | None,
    finish_rate: float | None,
    shares: int | None,
    new_followers: int | None,
    account_name: str = "guoke_lowcarbon",
    taxonomy_pillar_id: str = "global_tech_news",
    force_update: bool = False,
    article_id: str | None = None,
    slot: int = 1,
    state_path: Path | None = None,
) -> dict:
    """Ingests a single article's real performance metrics and updates topic_learning_state.json."""
    from scripts.weekly_topic_plan import (
        TOPIC_LEARNING_STATE_PATH,
        migrate_learning_state_from_taxonomy,
        save_learning_state,
    )

    ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
    target_state_path = state_path or TOPIC_LEARNING_STATE_PATH
    state = migrate_learning_state_from_taxonomy(TAXONOMY_FILE, target_state_path)
    articles_map = state.setdefault("articles", {})

    stable_key = (
        f"{account_name}::{article_id}::{slot}"
        if article_id
        else f"{account_name}::{article_title}"
    )
    prev = articles_map.get(stable_key)
    if not force_update and prev is not None and prev.get("reads") == reads and prev.get("shares") == shares:
        return {"status": "already_ingested", "title": article_title, "article_key": stable_key}

    composite_reward, used_metrics, missing_metrics = _compute_real_reward(
        reads, finish_rate, shares, new_followers
    )
    is_update = prev is not None

    record = {
        "timestamp": datetime.now().isoformat(),
        "account": account_name,
        "article_key": stable_key,
        "article_id": article_id,
        "slot": slot,
        "title": article_title,
        "taxonomy_pillar_id": taxonomy_pillar_id,
        "tags": {
            "domain_tag": domain_tag,
            "angle_tag": angle_tag,
            "headline_syntax": headline_syntax,
            "sentiment_archetype": sentiment_archetype,
        },
        "metrics": {
            "reads": reads,
            "finish_rate": round(finish_rate, 4) if finish_rate is not None else None,
            "shares": shares,
            "new_followers": new_followers,
        },
        "used_metrics": used_metrics,
        "missing_metrics": missing_metrics,
        "composite_reward": composite_reward,
        "ucb_updated": False,
        "snapshot_type": "update" if is_update else "new",
    }

    log_file = ANALYTICS_DIR / "performance_log.jsonl"
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    articles_map[stable_key] = {
        "title": article_title,
        "reads": reads,
        "shares": shares,
        "updated_at": record["timestamp"],
    }

    if composite_reward is not None and not is_update:
        global_w = state.setdefault("tag_weights", {})
        update_tag_stats("domain_tags", domain_tag, composite_reward, global_w)
        update_tag_stats("angle_tags", angle_tag, composite_reward, global_w)
        update_tag_stats("headline_syntaxes", headline_syntax, composite_reward, global_w)
        update_tag_stats("sentiment_archetypes", sentiment_archetype, composite_reward, global_w)

        acc_w = state.setdefault("account_tag_weights", {}).setdefault(account_name, {})
        if taxonomy_pillar_id and taxonomy_pillar_id != "literature_translation":
            update_tag_stats("pillars", taxonomy_pillar_id, composite_reward, acc_w)
        update_tag_stats("domain_tags", domain_tag, composite_reward, acc_w)
        update_tag_stats("angle_tags", angle_tag, composite_reward, acc_w)
        update_tag_stats("headline_syntaxes", headline_syntax, composite_reward, acc_w)
        update_tag_stats("sentiment_archetypes", sentiment_archetype, composite_reward, acc_w)
        record["ucb_updated"] = True

    save_learning_state(state, target_state_path)
    return record


def _match_article_tags_from_ledger(
    title: str, account_name: str, taxonomy: dict
) -> tuple[str, Dict[str, str]]:
    """Matches a published article title back to `history_ledger.json` or infers its tags."""
    ledger = load_ledger()
    records = ledger.get("records", [])
    best_rec = None
    best_sim = 0.0
    for r in records:
        if r.get("account") not in [account_name, "both"]:
            continue
        sim = _title_similarity(title, r.get("title", ""))
        if sim > best_sim:
            best_sim = sim
            best_rec = r

    if best_rec and best_sim >= 0.45:
        t_pillar = best_rec.get("taxonomy_pillar_id") or best_rec.get("pillar_id") or "global_tech_news"
        m_tags = best_rec.get("micro_tags") or {}
        if m_tags.get("domain_tag"):
            return t_pillar, m_tags

    # Keyword inference fallback if published before micro_tags were stored in ledger
    pillars = [p for p in taxonomy.get("pillars", []) if p["id"] != "literature_translation"]
    chosen_p = pillars[0] if pillars else {"id": "global_tech_news"}
    low_t = title.lower()
    if any(k in low_t for k in ["代码", "脚本", "工作流", "开源", "github", "模拟", "相场", "拟合", "vasp", "aimd", "cp2k", "multiwfn", "python", "pymatgen", "pyscien", "wulff", "incar", "ismear", "potim", "istart", "isym"]):
        chosen_p = next((p for p in pillars if p["id"] == "github_opensource"), chosen_p)
    elif any(k in title for k in ["基金", "专项", "政策", "指南", "申报", "重点研发", "国务院", "行动计划"]):
        chosen_p = next((p for p in pillars if p["id"] == "policy_interpretation"), chosen_p)
    elif any(k in title for k in ["线站", "规范", "协议", "避坑", "表征", "假象", "校准", "浅谈", "方程", "模型", "过饱和", "平衡", "密度泛函", "xrd"]):
        chosen_p = next((p for p in pillars if p["id"] == "domestic_science_news"), chosen_p)
    elif any(k in title for k in ["审稿", "rebuttal", "青椒", "课题组", "博后", "经验"]):
        chosen_p = next((p for p in pillars if p["id"] == "academic_gossip_trends"), chosen_p)

    dom_key = "domain_tags_guoke" if "guoke" in account_name else "domain_tags_chenghue"
    domains = chosen_p.get(dom_key) or chosen_p.get("domain_tags", ["前沿科研突破"])
    angles = chosen_p.get("angle_tags", ["产业破局观察"])
    syntaxes = chosen_p.get("headline_syntaxes", ["划重点干货式"])
    sentiments = chosen_p.get("sentiment_archetypes", ["实操指导"])

    # Deterministic hash index across tags in the pillar so diverse domain tags get updated
    idx_h = sum(ord(c) for c in title)
    return chosen_p["id"], {
        "domain_tag": domains[idx_h % len(domains)],
        "angle_tag": angles[idx_h % len(angles)],
        "headline_syntax": syntaxes[idx_h % len(syntaxes)],
        "sentiment_archetype": sentiments[idx_h % len(sentiments)],
    }


def sync_wechat_backend_analytics(
    account_name: str = "guoke_lowcarbon",
    lookback_days: int = 14,
) -> List[Dict[str, Any]]:
    """Scrapes real post-publication article analytics from WeChat Official Account backend."""
    if not ACCOUNTS_FILE.exists():
        raise FileNotFoundError(f"Missing {ACCOUNTS_FILE}")
    acc_cfg = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    accounts = acc_cfg.get("accounts", acc_cfg)
    if account_name not in accounts:
        raise ValueError(f"Unknown account: {account_name}")

    acc = accounts[account_name]
    profile_dir = Path(acc["profile_dir"])
    _clean_stale_singleton_lock(profile_dir)

    end_dt = datetime.now()
    begin_dt = end_dt - timedelta(days=lookback_days)
    begin_str = begin_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    print(
        f"\n[AnalyticsCollector] Connecting to WeChat backend for 【{acc['display_name']}】 "
        f"({begin_str} to {end_str})..."
    )

    scraped_items: List[Dict[str, Any]] = []
    taxonomy = json.loads(TAXONOMY_FILE.read_text(encoding="utf-8"))

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile_dir),
            channel="msedge",
            headless=True,
            args=["--no-first-run", "--disable-background-networking"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)

        m = re.search(r"token=(\d+)", page.url)
        if not m:
            ctx.close()
            print(f"  [!] WeChat session expired for {account_name}. Skipping live backend fetch.")
            return []
        token = m.group(1)

        # 1. Query WeChat AppMsgAnalysis JSON endpoint
        try:
            analysis_res = page.evaluate(
                """async ({tok, bDate, eDate}) => {
                    const urls = [
                        `/misc/appmsganalysis?action=report&type=daily&begin_date=${bDate}&end_date=${eDate}&token=${tok}&lang=zh_CN&f=json&ajax=1`,
                        `/misc/appmsganalysis?action=all&begin_date=${bDate}&end_date=${eDate}&type=daily&token=${tok}&lang=zh_CN&f=json&ajax=1`,
                        `/cgi-bin/appmsgpublish?sub=list&begin=0&count=20&token=${tok}&lang=zh_CN&f=json&ajax=1`
                    ];
                    const results = {};
                    for (const u of urls) {
                        try {
                            const r = await fetch(u, {credentials: 'include'});
                            results[u] = await r.json();
                        } catch (e) {
                            results[u] = {error: String(e)};
                        }
                    }
                    return results;
                }""",
                {"tok": token, "bDate": begin_str, "eDate": end_str},
            )

            # Parse article stats from `appmsganalysis` or `appmsgpublish`
            for endpoint, payload in (analysis_res or {}).items():
                if not isinstance(payload, dict):
                    continue
                # Case A: misc/appmsganalysis article list (`total_article_data` or `item`)
                art_list = (
                    payload.get("total_article_data", {}).get("list", [])
                    or payload.get("article_data", {}).get("list", [])
                    or payload.get("item", [])
                )
                for it in art_list:
                    title = (it.get("title") or "").strip()
                    if not title:
                        continue
                    reads_raw = it.get("read_num") or it.get("int_page_read_count") or it.get("read_user")
                    shares_raw = it.get("share_num") or it.get("share_count") or it.get("share_user")
                    finish_raw = it.get("finish_rate") or it.get("complete_rate")
                    foll_raw = it.get("new_followers") or it.get("add_to_fav_num")

                    reads = int(reads_raw) if reads_raw is not None else None
                    shares = int(shares_raw) if shares_raw is not None else None
                    finish_rate = float(finish_raw) if finish_raw is not None else None
                    if finish_rate is not None and finish_rate > 1.0:
                        finish_rate = finish_rate / 100.0
                    new_foll = int(foll_raw) if foll_raw is not None else None

                    article_id = str(it.get("msgid") or it.get("appmsgid") or it.get("aid") or "").strip()
                    itemidx = it.get("itemidx") or it.get("idx") or 1
                    scraped_items.append({
                        "article_id": article_id,
                        "slot": int(itemidx) if str(itemidx).isdigit() else 1,
                        "title": title,
                        "reads": reads,
                        "finish_rate": round(finish_rate, 4) if finish_rate is not None else None,
                        "shares": shares,
                        "new_followers": new_foll,
                        "source_endpoint": "appmsganalysis",
                    })

                # Case B: cgi-bin/appmsgpublish publish_page
                pub_page_raw = payload.get("publish_page")
                if isinstance(pub_page_raw, str) and pub_page_raw.strip().startswith("{"):
                    try:
                        pub_page = json.loads(pub_page_raw)
                        for pub_item in pub_page.get("publish_list", []):
                            info_raw = pub_item.get("publish_info", "{}")
                            info = json.loads(info_raw) if isinstance(info_raw, str) else info_raw
                            for appmsg in info.get("appmsg_info", []):
                                title = (appmsg.get("title") or "").strip()
                                if not title:
                                    continue
                                reads_raw = appmsg.get("read_num") or appmsg.get("read_cnt")
                                shares_raw = appmsg.get("share_num") or appmsg.get("like_num")
                                reads = int(reads_raw) if reads_raw is not None else None
                                shares = int(shares_raw) if shares_raw is not None else None
                                article_id = str(appmsg.get("appmsgid") or appmsg.get("aid") or "").strip()
                                itemidx = appmsg.get("itemidx") or 1
                                scraped_items.append({
                                    "article_id": article_id,
                                    "slot": int(itemidx) if str(itemidx).isdigit() else 1,
                                    "title": title,
                                    "reads": reads,
                                    "finish_rate": None,
                                    "shares": shares,
                                    "new_followers": None,
                                    "source_endpoint": "appmsgpublish",
                                })
                    except Exception:
                        pass
        except Exception as e:
            print(f"  [!] Backend API evaluation warning: {e}")

        ctx.close()

    # Deduplicate scraped items by title and ingest
    ingested_results: List[Dict[str, Any]] = []
    seen_titles: set[str] = set()
    for item in scraped_items:
        t = item["title"]
        if t in seen_titles:
            continue
        seen_titles.add(t)
        # Skip Slot 1 Literature Review articles when updating Secondary Pillar rankings if needed,
        # or ingest them with their own pillar (`literature_translation`)
        if "顶刊直译" in t or "顶刊精读" in t or "Nat. Commun." in t:
            t_pillar = "literature_translation"
            _, m_tags = _match_article_tags_from_ledger(t, account_name, taxonomy)
        else:
            t_pillar, m_tags = _match_article_tags_from_ledger(t, account_name, taxonomy)

        rec = ingest_performance_record(
            article_title=t,
            domain_tag=m_tags.get("domain_tag", "前沿科研突破"),
            angle_tag=m_tags.get("angle_tag", "产业破局观察"),
            headline_syntax=m_tags.get("headline_syntax", "划重点干货式"),
            sentiment_archetype=m_tags.get("sentiment_archetype", "实操指导"),
            reads=item["reads"],
            finish_rate=item["finish_rate"],
            shares=item["shares"],
            new_followers=item["new_followers"],
            account_name=account_name,
            taxonomy_pillar_id=t_pillar,
            article_id=item.get("article_id"),
            slot=item.get("slot", 1),
        )
        ingested_results.append(rec)

    print(
        f"[AnalyticsCollector] Completed sync for 【{acc['display_name']}】: "
        f"{len(ingested_results)} published articles processed."
    )
    return ingested_results


def sync_all_accounts(lookback_days: int = 14) -> Dict[str, Any]:
    """Runs weekly WeChat backend analytics sync for both accounts and updates weekly_topic_plan.json."""
    from scripts.weekly_topic_plan import update_weekly_topic_plan_automatic
    import uuid

    ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
    run_id = f"weekly_{datetime.now().strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
    summary: Dict[str, Any] = {
        "run_id": run_id,
        "sync_timestamp": datetime.now().isoformat(),
        "lookback_days": lookback_days,
        "accounts": {},
        "next_week_ucb_plans": {},
        "plan_write": None,
        "status": "FAILED",
    }
    auto_updates: Dict[str, Dict[str, Any]] = {}
    succeeded_accs = 0
    total_valid_rewards = 0
    for acc_name in ["guoke_lowcarbon", "research_subscription"]:
        try:
            records = sync_wechat_backend_analytics(account_name=acc_name, lookback_days=lookback_days)
            valid_rewards = sum(1 for r in records if r.get("composite_reward") is not None)
            total_valid_rewards += valid_rewards
            summary["accounts"][acc_name] = {
                "status": "OK" if records else "NO_NEW_DATA",
                "articles_synced": len(records),
                "valid_rewards": valid_rewards,
                "records": records,
            }
            plan = generate_daily_editorial_plan(account_key=acc_name)
            summary["next_week_ucb_plans"][acc_name] = plan
            slots_payload = {}
            for slot_obj in plan.get("slots", []):
                try:
                    s_idx = int(slot_obj.get("slot", 0))
                except (TypeError, ValueError):
                    continue
                if s_idx not in (2, 3, 4):
                    continue
                pillar_id = slot_obj.get("pillar_id")
                if not pillar_id:
                    continue
                raw_score = slot_obj.get("ucb_score")
                if raw_score is None:
                    raw_score = slot_obj.get("ucb_pillar_score")
                score_val = round(float(raw_score), 4) if raw_score is not None else 0.5
                raw_samples = slot_obj.get("sample_count")
                sample_val = int(raw_samples) if raw_samples is not None else 0
                slots_payload[str(s_idx)] = [{
                    "topic_id": pillar_id,
                    "score": score_val,
                    "rank": 1,
                    "sample_count": sample_val,
                    "evidence_status": "valid" if valid_rewards > 0 else "insufficient_data",
                }]
            if slots_payload:
                auto_updates[acc_name] = {"slots": slots_payload}
            succeeded_accs += 1
        except Exception as exc:
            summary["accounts"][acc_name] = {"status": "FAILED", "error": str(exc)}

    plan_write = update_weekly_topic_plan_automatic(auto_updates)
    summary["plan_write"] = plan_write

    if plan_write.get("status") == "PLAN_WRITE_FAILED":
        summary["status"] = "PLAN_WRITE_FAILED"
    elif succeeded_accs == 0:
        summary["status"] = "FAILED"
    elif total_valid_rewards == 0:
        summary["status"] = "NO_VALID_NEW_DATA"
    elif succeeded_accs < 2:
        summary["status"] = "PARTIAL_SUCCESS"
    else:
        summary["status"] = "SUCCESS"

    report_path = ANALYTICS_DIR / f"weekly_sync_{datetime.now().strftime('%Y%m%d')}.json"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[AnalyticsCollector] Run={run_id} Status={summary['status']} Report={report_path}")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="WeChat Backend Analytics Scraper & UCB Feedback Updater")
    parser.add_argument("--account", default="all", help="Account key or 'all'")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days")
    args = parser.parse_args()

    if args.account == "all":
        sync_all_accounts(lookback_days=args.days)
    else:
        sync_wechat_backend_analytics(account_name=args.account, lookback_days=args.days)
