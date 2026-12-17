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
from contextlib import contextmanager
import json
import hashlib
import os
import re
import socket
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

LEDGER_PATH = Path("data/editorial/history_ledger.json")
RESERVATIONS_PATH = Path("data/editorial/candidate_reservations.json")
DEFAULT_RESERVATION_TTL_SECONDS = 1800
_LEDGER_THREAD_LOCK = threading.RLock()
_LEDGER_LOCK_STATE = threading.local()
_RESERVATION_THREAD_LOCK = threading.RLock()
_RESERVATION_LOCK_STATE = threading.local()

def _normalize_text(text: str) -> str:
    """Removes HTML tags, spaces, and punctuations for pure textual comparison."""
    text_no_html = re.sub(r'<[^>]+>', '', text)
    pure_chars = re.sub(r'[^\w\u4e00-\u9fff]', '', text_no_html)
    return pure_chars.lower()


_BOILERPLATE_PREFIXES = (
    "撰文：", "审核：", "编辑：", "往期回顾", "本文由",
    "文献信息：", "项目信息：", "文件信息：", "🏷️",
)

_SALIENT_STOPWORDS = {
    "科学背景", "核心问题", "总结与展望", "研究背景", "机理揭示",
    "研究", "团队", "表明", "显示", "通过", "进行", "实现", "提升", "具有",
    "重要", "意义", "应用", "前景", "未来", "展望", "方法", "结果", "讨论",
    "结论", "实验", "理论", "计算", "模拟", "表征", "分析", "性能", "结构",
    "界面", "材料", "反应", "过程", "系统", "体系", "策略", "路径", "方向",
    "方面", "领域", "工作", "论文", "文章", "报道", "发表", "最新", "深入",
}


def strip_editorial_boilerplate(text: str) -> str:
    """Strip HTML tags, headers, bylines, metadata cards, URLs, and DOIs."""
    lines = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if (s.startswith("<!--") and s.endswith("-->")) or s.startswith("# "):
            continue
        if any(s.startswith(pfx) for pfx in _BOILERPLATE_PREFIXES):
            continue
        lines.append(s)
    joined = "\n".join(lines)
    joined = re.sub(r'<[^>]+>', ' ', joined)
    joined = re.sub(r'https?://\S+', ' ', joined)
    joined = re.sub(r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+', ' ', joined)
    return joined


def extract_headings_text(text: str) -> str:
    """Extract normalized section headings (## ...) without numbering."""
    headings = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("## "):
            h = re.sub(r'^\d+[\.\、\s]*', '', s[3:].strip())
            if h:
                headings.append(h)
    return " ".join(headings)


def extract_paragraphs(text: str) -> set[str]:
    """Extract normalized non-trivial body paragraphs (>= 25 chars)."""
    stripped = strip_editorial_boilerplate(text)
    out: set[str] = set()
    for para in re.split(r'\n+', stripped):
        norm = _normalize_text(para)
        if len(norm) >= 25:
            out.add(norm)
    return out


def extract_salient_terms(text: str) -> set[str]:
    """Extract 3-4 char Chinese terms and >=3 char alphanumeric tokens."""
    clean = strip_editorial_boilerplate(text)
    terms: set[str] = set()
    for seg in re.findall(r'[\u4e00-\u9fff]{3,}', clean):
        for n in (3, 4):
            for i in range(len(seg) - n + 1):
                w = seg[i:i + n]
                if w not in _SALIENT_STOPWORDS:
                    terms.add(w)
    for tok in re.findall(r'[A-Za-z][A-Za-z0-9\-]{2,}', clean):
        terms.add(tok.lower())
    return terms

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

def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259
                return False
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def _ledger_lock(timeout_seconds: float = 30.0):
    """Cross-process + re-entrant lock covering history_ledger.json read-modify-write."""
    target = Path(LEDGER_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    depths = getattr(_LEDGER_LOCK_STATE, "depths", None)
    if depths is None:
        depths = {}
        _LEDGER_LOCK_STATE.depths = depths
    key = str(target.resolve())

    with _LEDGER_THREAD_LOCK:
        current_depth = depths.get(key, 0)
        if current_depth > 0:
            depths[key] = current_depth + 1
            try:
                yield
            finally:
                depths[key] = depths.get(key, 1) - 1
            return

        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        fd: int | None = None
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                break
            except FileExistsError:
                reclaimed = False
                try:
                    raw = lock_path.read_text(encoding="utf-8")
                    meta = json.loads(raw) if raw.strip() else {}
                    owner_pid = int(meta.get("pid") or 0)
                    if owner_pid and not _pid_is_alive(owner_pid):
                        lock_path.unlink(missing_ok=True)
                        reclaimed = True
                    elif (time.time() - lock_path.stat().st_mtime) > 300.0:
                        lock_path.unlink(missing_ok=True)
                        reclaimed = True
                except OSError:
                    reclaimed = False
                except Exception:
                    try:
                        if (time.time() - lock_path.stat().st_mtime) > 300.0:
                            lock_path.unlink(missing_ok=True)
                            reclaimed = True
                    except OSError:
                        pass
                if reclaimed:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for history ledger lock: {lock_path}")
                time.sleep(0.05)

        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_ledger(data: dict) -> None:
    target = Path(LEDGER_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


@contextmanager
def _reservations_lock(timeout_seconds: float = 30.0):
    """Cross-process + re-entrant lock covering candidate_reservations.json read-modify-write."""
    target = Path(RESERVATIONS_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    depths = getattr(_RESERVATION_LOCK_STATE, "depths", None)
    if depths is None:
        depths = {}
        _RESERVATION_LOCK_STATE.depths = depths
    key = str(target.resolve())

    with _RESERVATION_THREAD_LOCK:
        current_depth = depths.get(key, 0)
        if current_depth > 0:
            depths[key] = current_depth + 1
            try:
                yield
            finally:
                depths[key] = depths.get(key, 1) - 1
            return

        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                break
            except FileExistsError:
                reclaimed = False
                try:
                    raw = lock_path.read_text(encoding="utf-8")
                    meta = json.loads(raw) if raw.strip() else {}
                    owner_pid = int(meta.get("pid") or 0)
                    if owner_pid and not _pid_is_alive(owner_pid):
                        lock_path.unlink(missing_ok=True)
                        reclaimed = True
                    elif (time.time() - lock_path.stat().st_mtime) > 120.0:
                        lock_path.unlink(missing_ok=True)
                        reclaimed = True
                except OSError:
                    reclaimed = False
                except Exception:
                    try:
                        if (time.time() - lock_path.stat().st_mtime) > 120.0:
                            lock_path.unlink(missing_ok=True)
                            reclaimed = True
                    except OSError:
                        pass
                if reclaimed:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for candidate reservation lock: {lock_path}")
                time.sleep(0.05)

        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_reservations(data: dict) -> None:
    target = Path(RESERVATIONS_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _load_reservations_unlocked() -> dict:
    target = Path(RESERVATIONS_PATH)
    if not target.is_file():
        return {"schema_version": 1, "reservations": []}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("reservations"), list):
            return data
    except Exception:
        pass
    return {"schema_version": 1, "reservations": []}


def _is_reservation_active(entry: dict, now_ts: float | None = None) -> bool:
    """Return True if a candidate reservation still belongs to a live, un-expired Pipeline run."""
    if not isinstance(entry, dict):
        return False
    now = time.time() if now_ts is None else float(now_ts)
    expires_at = float(entry.get("expires_at") or 0.0)
    owner_hostname = str(entry.get("hostname") or "").strip()
    local_hostname = socket.gethostname()
    same_host = (not owner_hostname) or (owner_hostname == local_hostname)

    lease_raw = str(entry.get("lease_path") or "").strip()
    if lease_raw:
        lease_path = Path(lease_raw)
        if lease_path.is_file():
            try:
                lease = json.loads(lease_path.read_text(encoding="utf-8"))
            except Exception:
                # Unreadable lease on disk: fail safe as active unless far past expiry
                return now <= max(expires_at, float(entry.get("updated_at") or 0.0) + 300.0)
            lease_host = str(lease.get("hostname") or owner_hostname or "").strip()
            lease_same_host = (not lease_host) or (lease_host == local_hostname)
            if not lease_same_host:
                return now <= expires_at
            try:
                lease_pid = int(lease.get("pid") or 0)
            except (TypeError, ValueError):
                lease_pid = 0
            if lease_pid > 0:
                return _pid_is_alive(lease_pid)
            return now <= expires_at
        # Lease file disappeared (run finished cleanly or died before cleanup):
        # if owner PID is gone or TTL expired, allow safe reclamation.
        try:
            pid = int(entry.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if same_host and pid > 0 and not _pid_is_alive(pid):
            return False
        return now <= expires_at

    try:
        pid = int(entry.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if same_host and pid > 0 and not _pid_is_alive(pid):
        return False
    return now <= expires_at


def _prune_stale_reservations(entries: list[dict], now_ts: float | None = None) -> list[dict]:
    now = time.time() if now_ts is None else float(now_ts)
    return [item for item in entries if _is_reservation_active(item, now_ts=now)]


_JOB_DIGEST_DATE_ISO_RE = re.compile(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})")
_JOB_DIGEST_DATE_CN_RE = re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日")


def is_recurring_job_digest(item: dict | None) -> bool:
    """Return True if a candidate/article/ledger record represents the recurring daily job digest."""
    if not isinstance(item, dict):
        return False
    if str(item.get("candidate_kind") or "").strip().lower() == "job_digest":
        return True
    if str(item.get("source_type") or "").strip().lower() == "job_harvester":
        return True
    for k in ("pillar_id", "collection_pillar_id", "topic_id"):
        v = str(item.get(k) or "").strip().lower()
        if v == "custom:job_digest" or v.startswith("custom:job_"):
            return True
    hay = " ".join(
        str(item.get(k) or "")
        for k in ("source_title", "topic_name", "title", "pillar_name")
    )
    return "职位信息即时汇总" in hay or "职位速递" in hay


def _extract_item_calendar_date(item: dict | None, *, default_today: bool = False) -> str:
    """Extract YYYY-MM-DD calendar date from metadata fields or title text."""
    if isinstance(item, dict):
        for k in ("date", "published_at", "saved_at", "created_at", "recorded_at"):
            val = str(item.get(k) or "").strip()
            if len(val) >= 10:
                m = _JOB_DIGEST_DATE_ISO_RE.search(val)
                if m:
                    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        for k in ("source_title", "topic_name", "title"):
            val = str(item.get(k) or "")
            m = _JOB_DIGEST_DATE_ISO_RE.search(val) or _JOB_DIGEST_DATE_CN_RE.search(val)
            if m:
                return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if default_today:
        return datetime.now().strftime("%Y-%m-%d")
    return ""


def _extract_candidate_identity(candidate: dict) -> dict:
    source_title = str(candidate.get("source_title") or "").strip()
    topic_name = str(candidate.get("topic_name") or candidate.get("title") or "").strip()
    raw_title = source_title or topic_name
    return {
        "doi": str(candidate.get("doi") or "").strip().lower(),
        "canonical_url": _normalize_url(str(candidate.get("source_url") or candidate.get("url") or "")),
        "source_id": str(candidate.get("source_id") or candidate.get("material_id") or "").strip(),
        "source_title": source_title,
        "topic_name": topic_name,
        "raw_title": raw_title,
        "normalized_title": normalize_topic_text(raw_title),
        "pillar_id": str(candidate.get("pillar_id") or "").strip(),
        "domain_tag": str(candidate.get("domain_tag") or "").strip(),
        "is_taxonomy_only": is_synthetic_taxonomy_candidate(candidate),
    }


def _candidate_vs_reservation(cand_id: dict, entry: dict) -> tuple[bool, str, dict]:
    r_account = str(entry.get("account_key") or "unknown")
    r_run_id = str(entry.get("run_id") or "unknown")
    r_slot = entry.get("slot")
    r_doi = str(entry.get("doi") or "").strip().lower()
    r_url = _normalize_url(str(entry.get("canonical_url") or ""))
    r_source_id = str(entry.get("source_id") or "").strip()
    r_title = str(entry.get("source_title") or entry.get("topic_name") or "").strip()
    r_norm_title = str(entry.get("normalized_title") or "").strip()

    if cand_id["doi"] and r_doi and cand_id["doi"] == r_doi:
        return True, (
            f"[并发预留 DOI 冲突] DOI '{cand_id['doi']}' 已被账号 {r_account} "
            f"(Run {r_run_id}, Slot {r_slot}) 预留。"
        ), {
            "match_type": "RESERVATION_DOI",
            "conflicting_account": r_account,
            "conflicting_run_id": r_run_id,
            "conflicting_slot": r_slot,
            "matched_title": r_title,
        }
    if cand_id["canonical_url"] and r_url and cand_id["canonical_url"] == r_url:
        return True, (
            f"[并发预留 URL 冲突] URL '{cand_id['canonical_url']}' 已被账号 {r_account} "
            f"(Run {r_run_id}, Slot {r_slot}) 预留。"
        ), {
            "match_type": "RESERVATION_URL",
            "conflicting_account": r_account,
            "conflicting_run_id": r_run_id,
            "conflicting_slot": r_slot,
            "matched_title": r_title,
        }
    if cand_id["source_id"] and r_source_id and cand_id["source_id"] == r_source_id:
        return True, (
            f"[并发预留来源 ID 冲突] source_id '{cand_id['source_id']}' 已被账号 {r_account} "
            f"(Run {r_run_id}, Slot {r_slot}) 预留。"
        ), {
            "match_type": "RESERVATION_SOURCE_ID",
            "conflicting_account": r_account,
            "conflicting_run_id": r_run_id,
            "conflicting_slot": r_slot,
            "matched_title": r_title,
        }
    distinct_by_doi = bool(cand_id["doi"] and r_doi and cand_id["doi"] != r_doi)
    distinct_by_source = bool(cand_id["source_id"] and r_source_id and cand_id["source_id"] != r_source_id)
    distinct_by_url = bool(cand_id["canonical_url"] and r_url and cand_id["canonical_url"] != r_url)
    if (
        not distinct_by_doi
        and not distinct_by_source
        and not distinct_by_url
        and not cand_id["is_taxonomy_only"]
        and not bool(entry.get("is_taxonomy_only"))
        and cand_id["raw_title"]
        and r_title
        and len(cand_id["raw_title"]) >= 8
        and len(r_title) >= 8
    ):
        exact_norm = bool(cand_id["normalized_title"] and r_norm_title and cand_id["normalized_title"] == r_norm_title)
        sim = _title_similarity(normalize_topic_text(cand_id["raw_title"]), normalize_topic_text(r_title))
        if exact_norm or sim >= 0.65:
            return True, (
                f"[并发预留标题冲突] 候选标题 '{cand_id['raw_title']}' 与账号 {r_account} "
                f"(Run {r_run_id}, Slot {r_slot}) 预留文章 '{r_title}' 相似度 {sim:.1%}。"
            ), {
                "match_type": "RESERVATION_TITLE",
                "conflicting_account": r_account,
                "conflicting_run_id": r_run_id,
                "conflicting_slot": r_slot,
                "matched_title": r_title,
                "similarity": round(sim, 4),
            }
    return False, "PASS", {}


def check_candidate_reservation_conflict(
    candidate: dict,
    account_name: str,
    *,
    run_id: str | None = None,
    ignore_slot: int | None = None,
    reservations_override: list[dict] | None = None,
) -> tuple[bool, str, dict]:
    """Check whether a candidate collides with another active pipeline run's reservation."""
    if not isinstance(candidate, dict):
        return False, "PASS", {}
    cand_is_job_digest = is_recurring_job_digest(candidate)
    cand_id = _extract_candidate_identity(candidate)
    if reservations_override is not None:
        entries = _prune_stale_reservations(list(reservations_override))
    else:
        with _reservations_lock():
            data = _load_reservations_unlocked()
            entries = _prune_stale_reservations(data.get("reservations", []))

    for entry in entries:
        e_run_id = str(entry.get("run_id") or "")
        e_slot = entry.get("slot")
        if run_id and e_run_id == str(run_id):
            # Own run recovery reuses its own reservation (unless explicitly ignoring another slot check).
            if ignore_slot is None or str(e_slot) == str(ignore_slot):
                continue
            continue
        if cand_is_job_digest and account_name and str(entry.get("account_key") or "") != str(account_name):
            continue
        is_conflict, reason, details = _candidate_vs_reservation(cand_id, entry)
        if is_conflict:
            return True, reason, details
    return False, "PASS", {}


def reserve_bundle_candidates(
    bundle_plan: list[dict],
    account_name: str,
    run_id: str,
    *,
    lease_path: str | Path | None = None,
    ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS,
) -> tuple[bool, list[dict]]:
    """Atomically verify against history ledger + active reservations, and write reservations for run_id."""
    if not run_id:
        raise ValueError("run_id is required to reserve bundle candidates.")
    now = time.time()
    ttl = max(60, int(ttl_seconds))
    lease_str = str(Path(lease_path).resolve()) if lease_path else ""
    hostname = socket.gethostname()
    pid = os.getpid()

    with _ledger_lock(), _reservations_lock():
        ledger_records = load_ledger().get("records", [])
        res_data = _load_reservations_unlocked()
        active_entries = _prune_stale_reservations(res_data.get("reservations", []), now_ts=now)
        other_entries = [e for e in active_entries if str(e.get("run_id") or "") != str(run_id)]

        conflicts: list[dict] = []
        new_entries: list[dict] = []
        prior_candidates: list[dict] = []

        for idx, cand in enumerate(bundle_plan, 1):
            slot = int(cand.get("slot") or idx)
            # 1) Cross-slot and history ledger check via check_upstream_candidate_duplicate (excluding reservations
            #    here so we test against other_entries under this same lock).
            is_dup, reason, details = check_upstream_candidate_duplicate(
                cand,
                account_name,
                batch_candidates=prior_candidates,
                check_reservations=False,
                records_override=ledger_records,
            )
            if is_dup:
                conflicts.append({"slot": slot, "reason": reason, **(details or {})})
                prior_candidates.append(cand)
                continue

            # 2) Active cross-account/cross-run reservation check
            cand_id = _extract_candidate_identity(cand)
            cand_is_job_digest = is_recurring_job_digest(cand)
            res_hit = False
            for entry in other_entries:
                if cand_is_job_digest and str(entry.get("account_key") or "") != str(account_name):
                    continue
                hit, r_reason, r_details = _candidate_vs_reservation(cand_id, entry)
                if hit:
                    conflicts.append({"slot": slot, "reason": r_reason, **(r_details or {})})
                    res_hit = True
                    break
            if not res_hit:
                new_entries.append({
                    "reservation_id": f"{run_id}_slot{slot}_{uuid.uuid4().hex[:8]}",
                    "account_key": str(account_name),
                    "run_id": str(run_id),
                    "slot": slot,
                    "doi": cand_id["doi"],
                    "canonical_url": cand_id["canonical_url"],
                    "source_id": cand_id["source_id"],
                    "source_title": cand_id["source_title"],
                    "normalized_title": cand_id["normalized_title"],
                    "topic_name": cand_id["topic_name"],
                    "pillar_id": cand_id["pillar_id"],
                    "domain_tag": cand_id["domain_tag"],
                    "is_taxonomy_only": cand_id["is_taxonomy_only"],
                    "pid": pid,
                    "hostname": hostname,
                    "lease_path": lease_str,
                    "created_at": now,
                    "updated_at": now,
                    "expires_at": now + ttl,
                })
            prior_candidates.append(cand)

        if conflicts:
            return False, conflicts

        res_data["schema_version"] = 1
        res_data["reservations"] = other_entries + new_entries
        _atomic_write_reservations(res_data)
        return True, []


def renew_candidate_reservations(
    run_id: str,
    *,
    ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS,
) -> int:
    """Extend TTL heartbeat for all active reservations belonging to run_id."""
    if not run_id:
        return 0
    now = time.time()
    ttl = max(60, int(ttl_seconds))
    renewed = 0
    with _reservations_lock():
        res_data = _load_reservations_unlocked()
        kept: list[dict] = []
        for entry in _prune_stale_reservations(res_data.get("reservations", []), now_ts=now):
            if str(entry.get("run_id") or "") == str(run_id):
                entry = dict(entry)
                entry["updated_at"] = now
                entry["expires_at"] = now + ttl
                entry["pid"] = os.getpid()
                entry["hostname"] = socket.gethostname()
                renewed += 1
            kept.append(entry)
        res_data["reservations"] = kept
        _atomic_write_reservations(res_data)
    return renewed


def release_candidate_reservations(run_id: str, *, slot: int | None = None) -> int:
    """Release reservations for run_id (all slots or a specific slot)."""
    if not run_id:
        return 0
    now = time.time()
    removed = 0
    with _reservations_lock():
        res_data = _load_reservations_unlocked()
        kept: list[dict] = []
        for entry in _prune_stale_reservations(res_data.get("reservations", []), now_ts=now):
            same_run = str(entry.get("run_id") or "") == str(run_id)
            same_slot = slot is None or int(entry.get("slot") or -1) == int(slot)
            if same_run and same_slot:
                removed += 1
                continue
            kept.append(entry)
        res_data["reservations"] = kept
        _atomic_write_reservations(res_data)
    return removed


def check_batch_content_duplicates(articles: list[dict]) -> list[dict]:
    """Check intra-batch substantive content/semantic overlap among generated Writer slots.

    Returns conflicts pointing at the later conflicting slot so earlier slots (especially Slot 1)
    are preserved whenever possible.
    """
    conflicts: list[dict] = []
    signals: list[tuple[dict, dict, str, str, str]] = []
    for idx, art in enumerate(articles, 1):
        slot = int(art.get("slot") or idx)
        title = str(art.get("title") or art.get("source_title") or "").strip()
        body = str(art.get("raw_markdown") or art.get("md_body") or art.get("html_body") or art.get("content") or "").strip()
        doi = str(art.get("doi") or "").strip().lower()
        url = _normalize_url(str(art.get("source_url") or art.get("url") or ""))
        sig = _compute_body_signals(title, body)
        signals.append((art, sig, doi, url, str(slot)))

    flagged_slots: set[int] = set()
    for i in range(len(signals)):
        art_i, sig_i, doi_i, url_i, slot_i_str = signals[i]
        slot_i = int(slot_i_str)
        title_i = sig_i["title"]
        for j in range(i + 1, len(signals)):
            art_j, sig_j, doi_j, url_j, slot_j_str = signals[j]
            slot_j = int(slot_j_str)
            if slot_j in flagged_slots:
                continue
            title_j = sig_j["title"]
            reason = None
            if doi_i and doi_j and doi_i == doi_j:
                reason = f"[同批次 DOI 冲突] Slot {slot_j} 与 Slot {slot_i} 使用了相同 DOI '{doi_j}'。"
            elif url_i and url_j and url_i == url_j:
                reason = f"[同批次 URL 冲突] Slot {slot_j} 与 Slot {slot_i} 使用了相同来源 URL '{url_j}'。"
            elif sig_i["body_sha256"] and sig_j["body_sha256"] and sig_i["body_sha256"] == sig_j["body_sha256"]:
                reason = f"[同批次正文完全重复] Slot {slot_j} 与 Slot {slot_i} 正文内容完全一致。"
            else:
                t_sim = _title_similarity(title_i, title_j) if (title_i and title_j) else 0.0
                if t_sim >= 0.60:
                    reason = (
                        f"[同批次标题高度相似] Slot {slot_j} '{title_j}' 与 Slot {slot_i} '{title_i}' "
                        f"相似度 {t_sim:.2%} >= 60%。"
                    )
                elif sig_i["para_hashes"] and sig_j["para_hashes"]:
                    p_ov = len(sig_i["para_hashes"] & sig_j["para_hashes"]) / max(
                        1, min(len(sig_i["para_hashes"]), len(sig_j["para_hashes"]))
                    )
                    if p_ov >= 0.30:
                        reason = f"[同批次段落重合] Slot {slot_j} 与 Slot {slot_i} 段落重合度 {p_ov:.2%} >= 30%。"
                if reason is None and len(sig_i["ngrams"]) >= 30 and len(sig_j["ngrams"]) >= 30:
                    c_sim = _jaccard_similarity(sig_i["ngrams"], sig_j["ngrams"])
                    c_cont = len(sig_i["ngrams"] & sig_j["ngrams"]) / min(len(sig_i["ngrams"]), len(sig_j["ngrams"]))
                    if c_sim >= 0.35 or c_cont >= 0.45:
                        reason = (
                            f"[同批次正文高重合] Slot {slot_j} 与 Slot {slot_i} "
                            f"3-gram Jaccard={c_sim:.2%}, 覆盖度={c_cont:.2%}。"
                        )
            if reason:
                flagged_slots.add(slot_j)
                conflicts.append({
                    "slot": slot_j,
                    "conflict_with_slot": slot_i,
                    "title": title_j,
                    "reason": reason,
                })
    return conflicts


def load_ledger() -> dict:
    if not LEDGER_PATH.exists():
        with _ledger_lock():
            if not LEDGER_PATH.exists():
                initial_data = {
                    "version": "1.0.0",
                    "description": "WeChat Publishing History Ledger for Zero-Duplicate Enforcement",
                    "records": []
                }
                _atomic_write_ledger(initial_data)
                return initial_data
    try:
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"version": "1.0.0", "records": []}


def save_ledger(data: dict):
    with _ledger_lock():
        _atomic_write_ledger(data)

def _compute_body_signals(title: str, body: str) -> dict:
    stripped = strip_editorial_boilerplate(body)
    norm_full = _normalize_text(body)
    norm_stripped = _normalize_text(stripped)
    paras = extract_paragraphs(body)
    para_hashes = [hashlib.sha256(p.encode("utf-8")).hexdigest()[:16] for p in paras]
    terms = extract_salient_terms(body)
    headings_txt = extract_headings_text(body)
    return {
        "title": title,
        "content_hash": hashlib.sha256(norm_full.encode("utf-8")).hexdigest(),
        "body_sha256": hashlib.sha256(norm_stripped.encode("utf-8")).hexdigest(),
        "ngrams": _get_ngrams(stripped or body, n=3),
        "para_hashes": set(para_hashes),
        "terms": terms,
        "headings_ngrams": _get_ngrams(headings_txt, n=2) if headings_txt else set(),
    }


_TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "from", "ref", "fbclid", "gclid",
}


def _normalize_url(url: str) -> str:
    """Normalize a source URL by lowercasing scheme/host, removing fragment/tracking params, and stripping trailing slash."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except Exception:
        return raw.lower().rstrip("/")
    if not parts.scheme and not parts.netloc:
        return raw.lower().rstrip("/")
    filtered_q = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(filtered_q), ""))


def _record_matches_account(record: dict, account_name: str) -> bool:
    """Return True if a ledger record belongs to account_name or has shared/legacy unknown ownership."""
    acc = str(account_name or "").strip()
    if not acc or acc.lower() in ("all", "both"):
        return True
    r_acc = str(record.get("account") or "").strip()
    if not r_acc or r_acc.lower() in ("unknown", "both"):
        # Conservative compatibility: never silently drop legacy records lacking account attribution
        return True
    return r_acc == acc


def is_synthetic_taxonomy_candidate(candidate: dict) -> bool:
    """Return True when candidate is only a taxonomy direction (domain_tag / 'pillar — domain_tag')
    without any real article/source identity (DOI, URL, source_id, source_title, or body).
    """
    if not isinstance(candidate, dict):
        return False
    if candidate.get("source_backed") is True or candidate.get("candidate_kind") == "source_backed":
        return False
    doi = str(candidate.get("doi") or "").strip()
    source_url = str(candidate.get("source_url") or candidate.get("url") or "").strip()
    source_id = str(candidate.get("source_id") or candidate.get("material_id") or "").strip()
    source_title = str(candidate.get("source_title") or "").strip()
    body = str(candidate.get("raw_markdown") or candidate.get("html_body") or candidate.get("content") or "").strip()
    if doi or source_url or source_id or source_title or len(body) >= 100:
        return False
    if candidate.get("candidate_kind") == "taxonomy_direction":
        return True
    domain_tag = str(candidate.get("domain_tag") or "").strip()
    pillar_name = str(candidate.get("pillar_name") or "").strip()
    topic_name = str(candidate.get("topic_name") or candidate.get("title") or "").strip()
    if not domain_tag:
        return False
    if topic_name == domain_tag:
        return True
    if pillar_name and topic_name == f"{pillar_name} — {domain_tag}":
        return True
    if topic_name.endswith(f"— {domain_tag}") or topic_name.endswith(f"- {domain_tag}"):
        return True
    return False


def check_duplicate(
    article: dict,
    account_name: str,
    ignore_appmsgid: Optional[str | int] = None,
    records_override: Optional[list[dict]] = None,
) -> tuple[bool, str]:
    """Checks a candidate article against historical ledger.
    Returns (is_duplicate: bool, reason: str).
    """
    records = records_override if records_override is not None else load_ledger().get("records", [])

    cand_titles = list(dict.fromkeys(
        t for t in (
            str(article.get("title") or "").strip(),
            str(article.get("source_title") or "").strip(),
        )
        if t
    ))
    cand_title = cand_titles[0] if cand_titles else ""
    cand_body = str(article.get("raw_markdown") or article.get("html_body") or article.get("content") or "").strip()
    cand_doi = str(article.get("doi") or "").strip()
    cand_url = _normalize_url(str(article.get("source_url") or article.get("url") or ""))
    cand_source_id = str(article.get("source_id") or article.get("material_id") or "").strip()

    if not cand_doi:
        doi_m = re.search(r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+', cand_body)
        if doi_m:
            cand_doi = doi_m.group(0).rstrip('.,;)"')

    sig = _compute_body_signals(cand_title, cand_body)
    cand_ngrams = sig["ngrams"]
    cand_hash = sig["content_hash"]
    cand_body_hash = sig["body_sha256"]

    cand_is_job_digest = is_recurring_job_digest(article)
    cand_date = _extract_item_calendar_date(article, default_today=True) if cand_is_job_digest else ""

    for r in records:
        if ignore_appmsgid and str(r.get("appmsgid")) == str(ignore_appmsgid):
            continue

        r_titles = list(dict.fromkeys(
            t for t in (
                str(r.get("title") or "").strip(),
                str(r.get("source_title") or "").strip(),
            )
            if t
        ))
        r_title = str(r.get("source_title") or r.get("title") or "")
        r_doi = str(r.get("doi") or "").strip()
        r_url = _normalize_url(str(r.get("source_url") or r.get("url") or ""))
        r_source_id = str(r.get("source_id") or r.get("material_id") or "").strip()
        r_hash = str(r.get("content_hash") or "")
        r_body_hash = str(r.get("body_sha256") or "")
        r_date = r.get("date", "unknown")
        r_acc = r.get("account", "unknown")
        same_account = _record_matches_account(r, account_name)

        # Recurring daily job digest: individual job URLs are deduplicated by job_digest_seen.json;
        # allow cross-day and cross-account digests unless the exact full body hash matches.
        if cand_is_job_digest:
            r_cal_date = _extract_item_calendar_date(r)
            if (not same_account) or (cand_date and r_cal_date and r_cal_date != cand_date):
                if (cand_hash and r_hash and cand_hash == r_hash) or (
                    cand_body_hash and r_body_hash and cand_body_hash == r_body_hash
                ):
                    return True, (
                        f"[正文完全重复拦截] 候选文章与历史记录 '{r_title}' ({r_date}, {r_acc}) 正文完全一致！"
                    )
                continue

        # 1. Exact DOI match violation (global across accounts)
        if cand_doi and r_doi and cand_doi.lower() == r_doi.lower():
            return True, (
                f"[DOI 重复红线拦截] 候选文章 DOI '{cand_doi}' 与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全冲突！"
                f"严禁复用已发论文材料。"
            )

        # 1b. Exact normalized Source URL match violation (global across accounts)
        if cand_url and r_url and cand_url == r_url:
            return True, (
                f"[来源 URL 重复红线拦截] 候选文章 URL '{cand_url}' 与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全冲突！"
            )

        # 1c. Exact Source ID / Material ID match violation (global across accounts)
        if cand_source_id and r_source_id and cand_source_id == r_source_id:
            return True, (
                f"[来源 ID 重复红线拦截] 候选文章 ID '{cand_source_id}' 与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全冲突！"
            )

        # 2. Exact Content SHA256 or boilerplate-stripped body SHA256 match (global across accounts)
        if (cand_hash and r_hash and cand_hash == r_hash) or (
            cand_body_hash and r_body_hash and cand_body_hash == r_body_hash
        ):
            return True, (
                f"[正文完全重复拦截] 候选文章正文哈希与历史记录 '{r_title}' ({r_date}, {r_acc}) 完全一致！"
            )

        # 3. Paragraph-level overlap (>= 30% of non-trivial paragraphs, global across accounts)
        r_para_hashes = set(r.get("paragraph_hashes", []))
        if r_para_hashes and sig["para_hashes"]:
            p_ov = len(sig["para_hashes"] & r_para_hashes) / max(1, min(len(sig["para_hashes"]), len(r_para_hashes)))
            if p_ov >= 0.30:
                return True, (
                    f"[段落级重复拦截] 候选正文与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                    f"段落重合度达 {p_ov:.2%} (阈值 >= 30%)！"
                )

        # 4. High Title Similarity (>= 0.60) — scoped to same account (or legacy unknown/both records)
        # Check all distinct candidate/record titles (both written `title` and `source_title`) so
        # Stage 6 writer-dedup proxies cannot mask a colliding Chinese draft title behind `source_title`.
        t_sim = 0.0
        matched_cand_title = cand_title
        matched_rec_title = r_title
        for ct in cand_titles:
            for rt in r_titles:
                s = _title_similarity(ct, rt)
                if s > t_sim:
                    t_sim = s
                    matched_cand_title = ct
                    matched_rec_title = rt
        if same_account and t_sim >= 0.60:
            return True, (
                f"[标题高相似度变体拦截] 候选标题 '{matched_cand_title}' 与历史记录 '{matched_rec_title}' ({r_date}, {r_acc}) "
                f"相似度达 {t_sim:.2%} (阈值 >= 60%)！严禁以标题变体形式重复推送同质内容。"
            )

        # 5. Content N-gram Overlap (Jaccard >= 0.35 or containment >= 0.45, global across accounts)
        r_ngrams = set(r.get("sample_ngrams", []))
        c_sim = 0.0
        c_cont = 0.0
        if r_ngrams and cand_ngrams and len(r_ngrams) >= 30 and len(cand_ngrams) >= 30:
            c_sim = _jaccard_similarity(cand_ngrams, r_ngrams)
            c_cont = len(cand_ngrams & r_ngrams) / min(len(cand_ngrams), len(r_ngrams))
            if c_sim >= 0.35 or c_cont >= 0.45:
                return True, (
                    f"[正文洗稿/高重合变体拦截] 候选正文与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                    f"3-gram Jaccard={c_sim:.2%}, 覆盖度={c_cont:.2%}！严禁复用历史正文段落。"
                )

        # 6. Anti-Paraphrase / Same-Topic Regeneration Guard — scoped to same account
        # Distinct-DOI topic exemption applies ONLY to genuine literature-review header articles
        # with an independent paper DOI (never to secondary articles citing a DOI in prose).
        if not same_account:
            continue
        is_literature_header = (
            int(article.get("slot") or 0) == 1
            or article.get("type") == "header"
            or bool(article.get("bundle_path"))
        )
        has_distinct_dois = bool(
            is_literature_header and cand_doi and r_doi and cand_doi.lower() != r_doi.lower()
        )
        if not has_distinct_dois and len(cand_body) >= 200:
            r_terms = set(r.get("salient_terms", []))
            r_h_ng = set(r.get("headings_ngrams", []))
            if r_terms and sig["terms"]:
                term_jac = _jaccard_similarity(sig["terms"], r_terms)
                h_sim = _jaccard_similarity(sig["headings_ngrams"], r_h_ng) if (sig["headings_ngrams"] and r_h_ng) else 0.0
                combo = 0.45 * t_sim + 0.30 * h_sim + 0.25 * term_jac
                if combo >= 0.28 or term_jac >= 0.25:
                    return True, (
                        f"[同主题改写/变体复现拦截] 候选文章与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                        f"综合语义重合={combo:.3f} (标题={t_sim:.2%}, 结构={h_sim:.2%}, 术语={term_jac:.2%}) 且无独立新DOI！"
                    )
            elif t_sim >= 0.42 and c_cont >= 0.06:
                return True, (
                    f"[同主题变体复现拦截] 候选文章与历史记录 '{r_title}' ({r_date}, {r_acc}) "
                    f"标题相似度={t_sim:.2%} 且 3-gram 覆盖={c_cont:.2%} 且无独立新DOI！"
                )

    return False, "PASS"


check_duplicate._is_real_check_duplicate = True  # type: ignore[attr-defined]


def record_draft_batch(account_name: str, articles: list[dict], appmsgid: int | str):
    """Appends newly generated/ingested articles to the history ledger."""
    with _ledger_lock():
        ledger = load_ledger()
        records = ledger.setdefault("records", [])
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        for idx, art in enumerate(articles):
            title = art.get("title", f"Article {idx+1}")
            body = str(art.get("raw_markdown") or art.get("html_body") or art.get("content") or "")
            
            # Extract DOI
            doi = art.get("doi", "")
            if not doi:
                doi_m = re.search(r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+', body)
                if doi_m:
                    doi = doi_m.group(0).rstrip('.,;)"')

            sig = _compute_body_signals(title, body)
            ngrams = sorted(sig["ngrams"])[:1500]
            
            record = {
                "id": f"{appmsgid}_{idx}",
                "appmsgid": str(appmsgid),
                "account": account_name,
                "slot": idx + 1,
                "pillar_id": art.get("pillar_id", ""),
                "taxonomy_pillar_id": art.get("taxonomy_pillar_id", art.get("pillar_id", "")),
                "topic_name": art.get("topic_name", ""),
                "source_title": art.get("source_title", ""),
                "source_url": art.get("source_url", ""),
                "source_id": art.get("source_id", ""),
                "material_id": art.get("material_id", ""),
                "micro_tags": art.get("micro_tags", {}),
                "title": title,
                "doi": doi,
                "content_hash": sig["content_hash"],
                "body_sha256": sig["body_sha256"],
                "paragraph_hashes": sorted(sig["para_hashes"])[:100],
                "salient_terms": sorted(sig["terms"])[:800],
                "headings_ngrams": sorted(sig["headings_ngrams"])[:300],
                "sample_ngrams": ngrams,
                "char_count": len(re.findall(r'[\u4e00-\u9fff]', body)),
                "date": now_str
            }
            records.append(record)
            
        save_ledger(ledger)
    print(f"[Ledger] Recorded {len(articles)} articles into {LEDGER_PATH} for account '{account_name}'.")

def initialize_seed_records():
    """Seeds the ledger with all past papers/articles so they can never be re-used."""
    with _ledger_lock():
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


_TOPIC_SYNONYM_MAP = (
    ("nørskov", "诺斯科夫"),
    ("norskov", "诺斯科夫"),
)


def normalize_topic_text(text: str) -> str:
    """Normalize accents/diacritics, punctuation, and known transliterations for topic comparison."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("ø", "o").replace("Ø", "o").lower()
    for src, dst in _TOPIC_SYNONYM_MAP:
        s = s.replace(src, dst)
    return _normalize_text(s)


def check_upstream_candidate_duplicate(
    candidate: dict,
    account_name: str,
    batch_candidates: Optional[list[dict]] = None,
    ignore_appmsgid: Optional[str | int] = None,
    *,
    run_id: str | None = None,
    check_reservations: bool = True,
    records_override: Optional[list[dict]] = None,
) -> tuple[bool, str, dict]:
    """Upstream source/topic-level duplicate & cross-slot check before Writer dispatch.

    Separates reusable taxonomy directions (`domain_tag` / `pillar_name — domain_tag`)
    from real article/source identities (`source_title`, `doi`, `source_url`, `source_id`).

    Returns (is_duplicate, reason, details).
    """
    source_title = str(candidate.get("source_title") or "").strip()
    raw_topic = str(candidate.get("topic_name") or candidate.get("title") or "").strip()
    title = source_title or raw_topic
    doi = str(candidate.get("doi") or "").strip()
    source_url = _normalize_url(str(candidate.get("source_url") or candidate.get("url") or ""))
    source_id = str(candidate.get("source_id") or candidate.get("material_id") or "").strip()
    is_taxonomy_only = is_synthetic_taxonomy_candidate(candidate)

    summary_parts = [
        title,
        str(candidate.get("canonical_topic") or ""),
        str(candidate.get("core_subject") or ""),
        str(candidate.get("research_question") or ""),
        str(candidate.get("key_method_or_tool") or ""),
        str(candidate.get("expected_content_scope") or ""),
        str(candidate.get("source_summary") or ""),
    ]
    combined_text = " ".join(p for p in summary_parts if p).strip()

    # 1. Cross-slot check within the same bundle
    norm_cand = normalize_topic_text(title)
    for other in (batch_candidates or []):
        other_source_title = str(other.get("source_title") or "").strip()
        other_raw_topic = str(other.get("topic_name") or other.get("title") or "").strip()
        other_title = other_source_title or other_raw_topic
        other_doi = str(other.get("doi") or "").strip()
        other_url = _normalize_url(str(other.get("source_url") or other.get("url") or ""))
        other_source_id = str(other.get("source_id") or other.get("material_id") or "").strip()

        if doi and other_doi and doi.lower() == other_doi.lower():
            return True, f"Cross-slot DOI collision with '{other_title}'", {"match_type": "CROSS_SLOT_DOI", "matched_title": other_title}
        if source_url and other_url and source_url == other_url:
            return True, f"Cross-slot URL collision with '{other_title}'", {"match_type": "CROSS_SLOT_URL", "matched_title": other_title}
        if source_id and other_source_id and source_id == other_source_id:
            return True, f"Cross-slot source_id collision with '{other_title}'", {"match_type": "CROSS_SLOT_SOURCE_ID", "matched_title": other_title}

        # Two source-backed articles with distinct DOIs/URLs/source_ids may share a domain_tag,
        # but must not share the same real article title.
        if title and other_title:
            sim = _title_similarity(normalize_topic_text(title), normalize_topic_text(other_title))
            if sim >= 0.60 or (norm_cand and norm_cand == normalize_topic_text(other_title)):
                return True, f"Cross-slot topic similarity {sim:.1%} with '{other_title}'", {"match_type": "CROSS_SLOT_TOPIC", "matched_title": other_title, "similarity": round(sim, 4)}

    # 1b. Check active cross-account/cross-run candidate reservations before ledger check.
    if check_reservations:
        res_dup, res_reason, res_details = check_candidate_reservation_conflict(
            candidate, account_name, run_id=run_id
        )
        if res_dup:
            return True, res_reason, res_details

    # 1c. Synthetic taxonomy directions (domain_tag / 'pillar — domain_tag' without real source identity)
    # are reusable across days and MUST NOT be blocked by historical domain_tag or topic_name entries.
    if is_taxonomy_only:
        return False, "PASS", {"match_type": "TAXONOMY_DIRECTION", "source_backed": False}

    # 1d. Recurring daily job digest: allow daily publication (individual job URLs are deduplicated
    # in job_harvester.py via 14-day cooldown). Only block a second digest for the same account on
    # the exact same calendar day.
    if is_recurring_job_digest(candidate):
        cand_date = _extract_item_calendar_date(candidate, default_today=True)
        hist_entries = (
            records_override
            if records_override is not None
            else (load_ledger().get("records", []) or load_ledger().get("articles", []))
        )
        for entry in hist_entries:
            if ignore_appmsgid is not None and str(entry.get("appmsgid", "")) == str(ignore_appmsgid):
                continue
            if not _record_matches_account(entry, account_name):
                continue
            if is_recurring_job_digest(entry) and _extract_item_calendar_date(entry) == cand_date:
                hist_title = str(entry.get("source_title") or entry.get("title") or "").strip()
                return (
                    True,
                    f"Same-day job digest already exists for {account_name} on {cand_date}: '{hist_title}'",
                    {"match_type": "SAME_DAY_JOB_DIGEST", "matched_title": hist_title, "date": cand_date},
                )
        return False, "PASS", {"match_type": "RECURRING_JOB_DIGEST", "source_backed": True}

    # 2. Standard 3-layer ledger check (DOI, normalized URL, source_id, title similarity, content 3-gram)
    art_proxy = {
        "title": title,
        "source_title": source_title,
        "doi": doi,
        "source_url": str(candidate.get("source_url") or candidate.get("url") or ""),
        "source_id": source_id,
        "content": combined_text,
    }
    is_dup, reason = check_duplicate(
        art_proxy,
        account_name,
        ignore_appmsgid=ignore_appmsgid,
        records_override=records_override,
    )
    if is_dup:
        return True, reason, {"match_type": "HISTORY_LEDGER", "matched_title": title}

    # 3. Normalized real-title / real-topic comparison (account-scoped, NEVER probing domain_tag alone)
    c_norm = normalize_topic_text(title)
    if c_norm:
        hist_entries = (
            records_override
            if records_override is not None
            else (load_ledger().get("records", []) or load_ledger().get("articles", []))
        )
        for entry in hist_entries:
            if ignore_appmsgid is not None and str(entry.get("appmsgid", "")) == str(ignore_appmsgid):
                continue
            if not _record_matches_account(entry, account_name):
                continue
            hist_title = str(entry.get("source_title") or entry.get("title") or "").strip()
            hist_topic = str(entry.get("topic_name") or "").strip()
            for h_probe in (hist_title, hist_topic):
                if not h_probe:
                    continue
                if hist_topic and title == hist_topic:
                    return (
                        True,
                        f"Exact historical topic match '{title}' with '{hist_title}'",
                        {"match_type": "EXACT_TOPIC", "matched_title": hist_title, "similarity": 1.0},
                    )
                sim_norm = _title_similarity(c_norm, normalize_topic_text(h_probe))
                if sim_norm >= 0.55:
                    return (
                        True,
                        f"Normalized topic similarity {sim_norm:.1%} (>= 55%) with historical '{h_probe}'",
                        {"match_type": "NORMALIZED_TOPIC", "matched_title": hist_title or h_probe, "similarity": round(sim_norm, 4)},
                    )

    return False, "PASS", {"match_type": "NONE", "source_backed": True}


def get_active_reserved_dois(exclude_run_id: str | None = None) -> set[str]:
    """Return active reserved DOIs owned by other live runs so Slot 1 discovery skips them."""
    with _reservations_lock():
        res_data = _load_reservations_unlocked()
        active = _prune_stale_reservations(res_data.get("reservations", []))
    dois: set[str] = set()
    for entry in active:
        if exclude_run_id and str(entry.get("run_id") or "") == str(exclude_run_id):
            continue
        d = str(entry.get("doi") or "").replace("https://doi.org/", "").strip().lower()
        if d:
            dois.add(d)
    return dois
