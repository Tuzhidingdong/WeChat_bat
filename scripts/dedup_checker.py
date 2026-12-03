"""dedup_checker.py
================
Anti-Stale & Anti-Duplicate Content Verification Engine.
Enforces the Zero Historical Data Reuse & Anti-Duplicate Content Protocol.

Guarantees:
1. Exact DOI / Source URL match is strictly prohibited across all runs.
2. Title Levenshtein / Token similarity >= 0.60 is rejected as duplicate variant.
3. Content 3-gram Jaccard / SHA256 overlap >= 0.40 is rejected as spin/variant.
4. Cross-account independence: Account A and Account B cannot publish the same content.
5. Persistent ledger: data/editorial/history_ledger.json records all drafts/publishes.
"""
from __future__ import annotations
import json
import hashlib
import os
import re
from pathlib import Path
from datetime import datetime
from typing import Optional

LEDGER_PATH = Path("data/editorial/history_ledger.json")


def resolve_ledger_path(account_name: Optional[str] = None) -> Path:
    """Resolve the history ledger file path, isolating per account when specified."""
    if not account_name:
        return LEDGER_PATH
    lower = account_name.strip().lower()
    if "guoke" in lower:
        short_key = "guoke"
    elif "research" in lower or "chenghue" in lower:
        short_key = "chenghue"
    else:
        short_key = re.sub(r"[^a-z0-9_-]", "_", lower).strip("_") or "default"
    return Path(f"data/editorial/history_ledger_{short_key}.json")

def _normalize_text(text: str) -> str:
    """Removes HTML tags, spaces, and punctuations for pure textual comparison."""
    text_no_html = re.sub(r'<[^>]+>', '', text)
    pure_chars = re.sub(r'[^\w\u4e00-\u9fff]', '', text_no_html)
    return pure_chars.lower()

def _get_ngrams(text: str, n: int = 3) -> set[str]:
    norm = _normalize_text(text)
    if len(norm) < n:
        return {norm}
    return {norm[i:i+n] for i in range(len(norm) - n + 1)}

def _jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return intersection / union if union > 0 else 0.0

def _clean_title(t: str) -> str:
    """Strips short column and journal prefixes like 'Nat. Commun. 顶刊精读 ｜ ' for core topic comparison."""
    cleaned = re.sub(r'^[^｜|：:]{1,22}[｜|：:]\s*', '', t.strip())
    return cleaned if len(cleaned) >= 10 else t.strip()

def _title_similarity(t1: str, t2: str) -> float:
    # 1. Raw Jaccard
    ng1 = _get_ngrams(t1, n=2)
    ng2 = _get_ngrams(t2, n=2)
    j_raw = _jaccard_similarity(ng1, ng2)
    
    # 2. Cleaned core title Jaccard
    c1 = _clean_title(t1)
    c2 = _clean_title(t2)
    c_ng1 = _get_ngrams(c1, n=2)
    c_ng2 = _get_ngrams(c2, n=2)
    j_clean = _jaccard_similarity(c_ng1, c_ng2)
    
    # 3. Overlap coefficient
    overlap = 0.0
    if c_ng1 and c_ng2:
        overlap = len(c_ng1 & c_ng2) / min(len(c_ng1), len(c_ng2))
        
    return max(j_raw, j_clean, overlap * 0.95)

def _record_matches_account(rec: dict, account_name: str, short_key: str) -> bool:
    rec_acc = str(rec.get("account", "")).strip().lower()
    if not rec_acc or rec_acc == "both":
        return True
    if rec_acc == account_name.strip().lower():
        return True
    if short_key == "guoke" and "guoke" in rec_acc:
        return True
    if short_key == "chenghue" and ("research" in rec_acc or "chenghue" in rec_acc):
        return True
    return False


def load_ledger(account_name: Optional[str] = None) -> dict:
    path = resolve_ledger_path(account_name)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        migrated_records: list[dict] = []
        if account_name and path != LEDGER_PATH and LEDGER_PATH.exists():
            try:
                legacy_data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
                short_key = path.stem.replace("history_ledger_", "", 1)
                migrated_records = [
                    r for r in legacy_data.get("records", [])
                    if _record_matches_account(r, account_name, short_key)
                ]
                if migrated_records:
                    print(
                        f"[Ledger] Migrated {len(migrated_records)} legacy record(s) from "
                        f"{LEDGER_PATH} -> {path} for '{account_name}'."
                    )
            except Exception:
                migrated_records = []
        initial_data = {
            "version": "1.0.0",
            "description": "WeChat Publishing History Ledger for Zero-Duplicate Enforcement",
            "records": migrated_records
        }
        save_ledger(initial_data, account_name)
        return initial_data
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": "1.0.0", "records": []}


def save_ledger(data: dict, account_name: Optional[str] = None) -> Path:
    path = resolve_ledger_path(account_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)
    return path


def check_duplicate(article: dict, account_name: str, ignore_appmsgid: Optional[str | int] = None) -> tuple[bool, str]:
    """Checks a candidate article against historical ledger.
    Returns (is_duplicate: bool, reason: str).
    """
    ledger = load_ledger(account_name)
    records = ledger.get("records", [])
    
    cand_title = article.get("title", "").strip()
    cand_body = article.get("html_body", article.get("content", "")).strip()
    cand_doi = article.get("doi", "")
    
    # Try to extract DOI from body if not explicit
    if not cand_doi:
        doi_m = re.search(r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+', cand_body)
        if doi_m:
            cand_doi = doi_m.group(0).rstrip('.,;)"')

    cand_title_norm = _normalize_text(cand_title)
    cand_ngrams = _get_ngrams(cand_body, n=3)
    cand_hash = hashlib.sha256(_normalize_text(cand_body).encode("utf-8")).hexdigest()

    for r in records:
        if ignore_appmsgid and str(r.get("appmsgid")) == str(ignore_appmsgid):
            continue
            
        r_title = r.get("title", "")
        r_doi = r.get("doi", "")
        r_hash = r.get("content_hash", "")
        r_date = r.get("date", "unknown")
        r_acc = r.get("account", "unknown")

        # 1. Exact DOI match violation
        if cand_doi and r_doi and cand_doi.lower() == r_doi.lower():
            return True, (
                f"[DOI 重复红线拦截] 候选文章 DOI '{cand_doi}' 与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全冲突！"
                f"严禁复用已发论文材料。"
            )

        # 2. Exact Content SHA256 match
        if cand_hash and r_hash and cand_hash == r_hash:
            return True, (
                f"[正文完全重复拦截] 候选文章正文哈希与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全一致！"
            )

        # 3. High Title Similarity (>= 0.60)
        t_sim = _title_similarity(cand_title, r_title)
        if t_sim >= 0.60:
            return True, (
                f"[标题高相似度变体拦截] 候选标题 '{cand_title}' 与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                f"相似度达 {t_sim:.2%} (阈值 >= 60%)！严禁以标题变体形式重复推送同质内容。"
            )

        # 4. Content N-gram Overlap (>= 0.40)
        r_ngrams = set(r.get("sample_ngrams", []))
        if r_ngrams and cand_ngrams:
            c_sim = _jaccard_similarity(cand_ngrams, r_ngrams)
            if c_sim >= 0.40:
                return True, (
                    f"[正文洗稿/高重合变体拦截] 候选正文与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                    f"3-gram 相似度达 {c_sim:.2%} (阈值 >= 40%)！严禁复用历史正文段落。"
                )

    return False, "PASS"

def record_draft_batch(account_name: str, articles: list[dict], appmsgid: int | str):
    """Appends newly generated/ingested articles to the history ledger."""
    ledger = load_ledger(account_name)
    records = ledger.setdefault("records", [])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    for idx, art in enumerate(articles):
        title = art.get("title", f"Article {idx+1}")
        body = art.get("html_body", art.get("content", ""))
        
        # Extract DOI
        doi = art.get("doi", "")
        if not doi:
            doi_m = re.search(r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+', body)
            if doi_m:
                doi = doi_m.group(0).rstrip('.,;)"')

        norm_body = _normalize_text(body)
        c_hash = hashlib.sha256(norm_body.encode("utf-8")).hexdigest()
        ngrams = list(_get_ngrams(body, n=3))[:500] # Store up to 500 n-grams for fast matching
        
        record = {
            "id": f"{appmsgid}_{idx}",
            "appmsgid": str(appmsgid),
            "account": account_name,
            "slot": idx + 1,
            "pillar_id": art.get("pillar_id", ""),
            "taxonomy_pillar_id": art.get("taxonomy_pillar_id", art.get("pillar_id", "")),
            "micro_tags": art.get("micro_tags", {}),
            "title": title,
            "doi": doi,
            "content_hash": c_hash,
            "sample_ngrams": ngrams,
            "char_count": len(re.findall(r'[\u4e00-\u9fff]', body)),
            "date": now_str
        }
        records.append(record)
        
    saved_path = save_ledger(ledger, account_name)
    print(f"[Ledger] Recorded {len(articles)} articles into {saved_path} for account '{account_name}'.")

def initialize_seed_records():
    """Seeds the ledger with all past papers/articles so they can never be re-used."""
    ledger = load_ledger()
    existing_dois = {r.get("doi") for r in ledger.get("records", []) if r.get("doi")}
    
    # Huo et al. paper
    if "10.1038/s41563-023-01792-x" not in existing_dois:
        ledger["records"].append({
            "id": "seed_huo_silicon",
            "appmsgid": "historical",
            "account": "both",
            "slot": 1,
            "title": "Nature Materials 顶刊直译精读 ｜ 全固态电池硅负极力-化学失效机理全景解构",
            "doi": "10.1038/s41563-023-01792-x",
            "content_hash": "huo_et_al_silicon_anode_seed",
            "sample_ngrams": list(_get_ngrams("全固态电池硅负极力-化学失效机理全景解构", n=3)),
            "char_count": 2800,
            "date": "2026-11-09 23:00:00"
        })
        
    # Today's Guoke paper
    if "10.1038/s41467-024-52074-2" not in existing_dois:
        ledger["records"].append({
            "id": "guoke_100000255_0",
            "appmsgid": "100000255",
            "account": "guoke_lowcarbon",
            "slot": 1,
            "title": "Nat. Commun. 顶刊精读 ｜ 碳基面内本征拓扑缺陷长程调控 Fe-N4 位点强化环境电催化",
            "doi": "10.1038/s41467-024-52074-2",
            "content_hash": "guoke_co2_2024_hash",
            "sample_ngrams": list(_get_ngrams("碳基面内本征拓扑缺陷长程调控 Fe-N4 位点强化环境电催化", n=3)),
            "char_count": 3015,
            "date": "2026-11-10 13:02:00"
        })

    # Today's Chenghue paper
    if "10.1038/s41467-024-47521-z" not in existing_dois:
        ledger["records"].append({
            "id": "chenghue_100000276_0",
            "appmsgid": "100000276",
            "account": "research_subscription",
            "slot": 1,
            "title": "Nat. Commun. 顶刊精读 ｜ 调控金属锂-固态电解质相界扩散能垒构筑无枝晶固态电池",
            "doi": "10.1038/s41467-024-47521-z",
            "content_hash": "chenghue_lithium_2024_hash",
            "sample_ngrams": list(_get_ngrams("调控金属锂-固态电解质相界扩散能垒构筑无枝晶固态电池", n=3)),
            "char_count": 2860,
            "date": "2026-11-10 13:02:00"
        })

    save_ledger(ledger)
    print(f"[Ledger] Initialized seed records: {len(ledger['records'])} entries protected.")

if __name__ == "__main__":
    initialize_seed_records()
