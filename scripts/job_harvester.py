"""Free, live, multi-source job posting harvester for the `职位信息即时汇总` custom topic.

Fetches real, currently open academic & industry job postings with exact original
application URLs from free public RSS feeds, public ATS JSON APIs (Greenhouse,
Lever, Ashby), and public domestic recruitment pages.

Design invariants:
- Zero paid APIs, zero browser launch, zero extra pip dependencies (stdlib only).
- Strictly fail-open: individual source timeouts/404s are skipped silently.
- Account-specific curation:
  * `research_subscription` (成核生长): Academia-focused (domestic & overseas universities,
    CAS/national labs, postdoc/faculty/researcher roles in materials, chemistry,
    microscopy, physics, energy).
  * `guoke_lowcarbon` (国科低碳视界): Industry-focused (domestic & overseas R&D,
    engineering, battery, catalysis, green energy, carbon removal, AI4S roles).
- Cross-day URL deduplication via `data/runtime/job_digest_seen.json` (14-day cooldown,
  with graceful fallback so it never blocks delivery).
"""
from __future__ import annotations

import html
import json
import re
import urllib.request
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from .common import ROOT
except ImportError:
    from common import ROOT

DEFAULT_SEEN_PATH = ROOT / "data" / "runtime" / "job_digest_seen.json"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_JOB_TOPIC_HINTS = ("job", "recruit", "career", "hiring", "职位", "招聘", "岗位")

_CHINA_LOCATION_HINTS = (
    "china", "beijing", "shanghai", "shenzhen", "hangzhou", "suzhou", "nanjing",
    "wuhan", "hefei", "guangzhou", "chengdu", "ningbo", "tianjin", "xi'an", "xian",
    "hong kong", "macau", "westlake", "peking", "tsinghua", "fudan", "ustc",
    "zhejiang", "sjtu", "cas", "yongjiang", "中国", "北京", "上海", "深圳", "杭州",
    "广州", "南京", "合肥", "武汉", "苏州", "成都", "宁波", "中科院", "中国科学院",
)

_ACADEMIC_KEYWORDS = (
    "postdoc", "postdoctoral", "professor", "faculty", "fellow", "researcher",
    "scientist", "phd", "doctoral", "lecturer", "investigator", "materials",
    "chemistry", "chemical", "physics", "energy", "catalysis", "battery",
    "microscopy", "nanomaterial", "crystal", "semiconductor", "quantum",
    "博士后", "研究员", "教授", "科研", "课题组", "实验室", "材料", "化学",
    "物理", "能源", "催化", "电镜", "光电", "理化", "微电子", "半导体", "纳米",
)

_INDUSTRY_RND_KEYWORDS = (
    "engineer", "scientist", "research", "r&d", "battery", "cell", "cathode",
    "anode", "electrolyte", "catalys", "electrochem", "hydrogen", "energy",
    "thermal", "carbon", "process", "materials", "chemical", "simulation",
    "modeling", "computational", "ai", "ml", "machine learning", "chemist",
    "physicist", "manufacturing", "pilot", "scale", "geothermal", "storage",
    "研发", "工程", "材料", "能源", "电池", "催化", "化工", "低碳", "环保",
    "新能源", "智能", "算力", "算法", "半导体", "储能", "氢能", "技术",
)

_ACADEMIC_RSS_SOURCES: list[dict[str, str]] = [
    # Nature Careers (global top-tier academia & research)
    {"id": "nature_materials", "name": "Nature Careers (Materials)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=materials", "category": "学术界"},
    {"id": "nature_chemistry", "name": "Nature Careers (Chemistry)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=chemistry", "category": "学术界"},
    {"id": "nature_physics", "name": "Nature Careers (Physics)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=physics", "category": "学术界"},
    {"id": "nature_energy", "name": "Nature Careers (Energy)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=energy", "category": "学术界"},
    {"id": "nature_engineering", "name": "Nature Careers (Engineering)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=engineering", "category": "学术界"},
    {"id": "nature_postdoc", "name": "Nature Careers (Postdoc)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=postdoctoral", "category": "学术界"},
    {"id": "nature_comp", "name": "Nature Careers (Computational)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=computational", "category": "学术界"},
    {"id": "nature_nano", "name": "Nature Careers (Nanotech)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=nanotechnology", "category": "学术界"},
    {"id": "nature_catalysis", "name": "Nature Careers (Catalysis)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=catalysis", "category": "学术界"},
    {"id": "nature_semicond", "name": "Nature Careers (Semiconductor)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=semiconductor", "category": "学术界"},
    # Science Careers (AAAS)
    {"id": "science_chemistry", "name": "Science Careers (Chemistry)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=chemistry", "category": "学术界"},
    {"id": "science_materials", "name": "Science Careers (Materials)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=materials", "category": "学术界"},
    {"id": "science_physics", "name": "Science Careers (Physics)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=physics", "category": "学术界"},
    {"id": "science_engineering", "name": "Science Careers (Engineering)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=engineering", "category": "学术界"},
    {"id": "science_postdoc", "name": "Science Careers (Postdoc)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=postdoc", "category": "学术界"},
    # Times Higher Education UniJobs (UK/Europe/Asia/Global universities)
    {"id": "the_materials", "name": "THE UniJobs (Materials)", "url": "https://www.timeshighereducation.com/unijobs/jobsrss/?Keywords=materials", "category": "学术界"},
    {"id": "the_chemistry", "name": "THE UniJobs (Chemistry)", "url": "https://www.timeshighereducation.com/unijobs/jobsrss/?Keywords=chemistry", "category": "学术界"},
    {"id": "the_physics", "name": "THE UniJobs (Physics)", "url": "https://www.timeshighereducation.com/unijobs/jobsrss/?Keywords=physics", "category": "学术界"},
    {"id": "the_engineering", "name": "THE UniJobs (Engineering)", "url": "https://www.timeshighereducation.com/unijobs/jobsrss/?Keywords=engineering", "category": "学术界"},
    # Chronicle of Higher Education (North America faculty & research)
    {"id": "chronicle_chem", "name": "Chronicle Jobs (Chemistry)", "url": "https://jobs.chronicle.com/jobsrss/?Keywords=chemistry", "category": "学术界"},
    {"id": "chronicle_phys", "name": "Chronicle Jobs (Physics)", "url": "https://jobs.chronicle.com/jobsrss/?Keywords=physics", "category": "学术界"},
    {"id": "chronicle_mat", "name": "Chronicle Jobs (Materials)", "url": "https://jobs.chronicle.com/jobsrss/?Keywords=materials", "category": "学术界"},
    # Physics Today (AIP), Physics World (IOP), Chemistry World (RSC)
    {"id": "physicstoday", "name": "Physics Today Jobs", "url": "https://jobs.physicstoday.org/jobsrss/", "category": "学术界"},
    {"id": "physicsworld", "name": "Physics World Jobs (IOP)", "url": "https://www.physicsworldjobs.com/jobsrss/", "category": "学术界"},
    {"id": "physicsworld_mat", "name": "Physics World Jobs (Materials)", "url": "https://www.physicsworldjobs.com/jobsrss/?Keywords=materials", "category": "学术界"},
    {"id": "physicsworld_q", "name": "Physics World Jobs (Quantum)", "url": "https://www.physicsworldjobs.com/jobsrss/?Keywords=quantum", "category": "学术界"},
    {"id": "chemworld", "name": "Chemistry World Jobs (RSC)", "url": "https://jobs.chemistryworld.com/jobsrss/", "category": "学术界"},
]

_INDUSTRY_RSS_SOURCES: list[dict[str, str]] = [
    {"id": "science_industry", "name": "Science Careers (Industry)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=industry", "category": "产业界"},
    {"id": "science_energy_ind", "name": "Science Careers (Energy)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=energy", "category": "产业界"},
    {"id": "science_battery_ind", "name": "Science Careers (Battery)", "url": "https://jobs.sciencecareers.org/jobsrss/?Keywords=battery", "category": "产业界"},
    {"id": "nature_energy_ind", "name": "Nature Careers (Energy & R&D)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=energy", "category": "产业界"},
    {"id": "nature_battery_ind", "name": "Nature Careers (Battery)", "url": "https://www.nature.com/naturecareers/jobsrss/?Keywords=battery", "category": "产业界"},
    {"id": "chemworld_mat_ind", "name": "Chemistry World Jobs (Materials)", "url": "https://jobs.chemistryworld.com/jobsrss/?Keywords=materials", "category": "产业界"},
    {"id": "physicsworld_energy_ind", "name": "Physics World Jobs (Energy)", "url": "https://www.physicsworldjobs.com/jobsrss/?Keywords=energy", "category": "产业界"},
    {"id": "the_energy_ind", "name": "THE UniJobs (Energy)", "url": "https://www.timeshighereducation.com/unijobs/jobsrss/?Keywords=energy", "category": "产业界"},
]

_INDUSTRY_GREENHOUSE_BOARDS: list[dict[str, str]] = [
    {"slug": "redwoodmaterials", "org": "Redwood Materials", "focus": "电池回收与正极材料"},
    {"slug": "fervoenergy", "org": "Fervo Energy", "focus": "增强型地热清洁能源"},
    {"slug": "solidpower", "org": "Solid Power", "focus": "全固态电池研发"},
    {"slug": "rondoenergy", "org": "Rondo Energy", "focus": "零碳工业热储能"},
    {"slug": "isomorphiclabs", "org": "Isomorphic Labs", "focus": "AI for Science 分子设计"},
    {"slug": "lucidmotors", "org": "Lucid Motors", "focus": "新能源汽车与动力电池"},
    {"slug": "sesai", "org": "SES AI", "focus": "锂金属电池与AI材料研发"},
    {"slug": "group14", "org": "Group14 Technologies", "focus": "硅碳复合材料电池负极"},
    {"slug": "kairospower", "org": "Kairos Power", "focus": "氟盐冷却高温先进核能"},
    {"slug": "oklo", "org": "Oklo", "focus": "先进模块化清洁核电"},
    {"slug": "aircompany", "org": "Air Company", "focus": "CO2捕集转化可持续航空燃料"},
    {"slug": "psiquantum", "org": "PsiQuantum", "focus": "光量子计算与半导体芯片"},
]

_INDUSTRY_LEVER_BOARDS: list[dict[str, str]] = [
    {"slug": "sila", "org": "Sila Nanotechnologies", "focus": "下一代硅碳负极电池材料"},
    {"slug": "charmindustrial", "org": "Charm Industrial", "focus": "碳移除与生物油固碳"},
]

_INDUSTRY_ASHBY_BOARDS: list[dict[str, str]] = [
    {"slug": "twelve", "org": "Twelve", "focus": "CO2电催化还原与可持续燃料"},
    {"slug": "formenergy", "org": "Form Energy", "focus": "铁-空气长时储能系统"},
    {"slug": "periodic-labs", "org": "Periodic Labs", "focus": "AI驱动材料与物理科学研究"},
]

_GAOXIAOJOB_COLUMNS: dict[str, list[dict[str, str]]] = {
    "academic": [
        {"col": "240", "name": "高校人才网·高校教学科研人才", "url": "https://www.gaoxiaojob.com/column/240.html"},
        {"col": "241", "name": "高校人才网·高校实验与助理岗", "url": "https://www.gaoxiaojob.com/column/241.html"},
        {"col": "247", "name": "高校人才网·中科院系统", "url": "https://www.gaoxiaojob.com/column/247.html"},
        {"col": "249", "name": "高校人才网·自然与应用科研机构", "url": "https://www.gaoxiaojob.com/column/249.html"},
    ],
    "industry": [
        {"col": "250", "name": "高校人才网·企业研发机构", "url": "https://www.gaoxiaojob.com/column/250.html"},
        {"col": "259", "name": "高校人才网·知名企业研发/技术岗", "url": "https://www.gaoxiaojob.com/column/259.html"},
        {"col": "262", "name": "高校人才网·创新型科技企业", "url": "https://www.gaoxiaojob.com/column/262.html"},
        {"col": "260", "name": "高校人才网·国有科技与产业企业", "url": "https://www.gaoxiaojob.com/column/260.html"},
        {"col": "247", "name": "高校人才网·中科院院所/工程岗", "url": "https://www.gaoxiaojob.com/column/247.html"},
        {"col": "249", "name": "高校人才网·应用研究院/工程岗", "url": "https://www.gaoxiaojob.com/column/249.html"},
    ],
}


def is_job_digest_slot(slot_cand: dict[str, Any] | None) -> bool:
    """Return True if a secondary slot represents the live job-digest custom topic."""
    if not isinstance(slot_cand, dict):
        return False
    hay = " ".join(
        str(slot_cand.get(k) or "")
        for k in ("topic_id", "pillar_id", "collection_pillar_id", "topic_name", "pillar_name")
    ).lower()
    return any(h in hay for h in _JOB_TOPIC_HINTS)


def _clean_html(text: str, max_len: int = 240) -> str:
    if not text:
        return ""
    s = html.unescape(str(text))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def _clean_job_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw.startswith("http"):
        return raw
    try:
        parts = urlsplit(raw)
        filtered = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if not k.lower().startswith("utm_") and k.lower() != "trackid"
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), ""))
    except Exception:
        return raw


def _infer_region(text: str) -> str:
    low = (text or "").lower()
    if any(h in low for h in _CHINA_LOCATION_HINTS):
        return "国内"
    return "海外"


def _http_get(url: str, timeout: int = 8, max_bytes: int = 512 * 1024) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json, application/rss+xml, application/xml, text/html;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes)


def _fetch_rss_jobs(source: dict[str, str], timeout: int = 8) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        raw = _http_get(source["url"], timeout=timeout)
        root = ET.fromstring(raw)
    except Exception:
        return items

    for node in root.iter():
        if node.tag.split("}")[-1] not in ("item", "entry"):
            continue
        title = ""
        link = ""
        desc = ""
        pub = ""
        for ch in node:
            tag = ch.tag.split("}")[-1]
            if tag == "title" and not title:
                title = "".join(ch.itertext()).strip()
            elif tag == "link" and not link:
                link = (ch.attrib.get("href") or (ch.text or "")).strip()
            elif tag in ("description", "summary") and not desc:
                desc = "".join(ch.itertext()).strip()
            elif tag in ("pubDate", "published", "updated") and not pub:
                pub = "".join(ch.itertext()).strip()
        if not title or not link or not link.startswith("http"):
            continue
        org = ""
        clean_title = _clean_html(title, max_len=160)
        if ":" in clean_title:
            left, right = clean_title.split(":", 1)
            if 2 <= len(left.strip()) <= 70 and len(right.strip()) >= 8:
                org = left.strip()
                clean_title = right.strip()
        summary = _clean_html(desc, max_len=220)
        region = _infer_region(f"{org} {clean_title} {summary}")
        items.append({
            "title": clean_title,
            "organization": org or source["name"],
            "location": "中国" if region == "国内" else "海外/国际",
            "region": region,
            "category": source["category"],
            "source_name": source["name"],
            "published_at": pub[:25],
            "summary": summary,
            "url": link,
        })
    return items


def _fetch_greenhouse_jobs(board: dict[str, str], timeout: int = 8) -> list[dict[str, Any]]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board['slug']}/jobs"
    items: list[dict[str, Any]] = []
    try:
        data = json.loads(_http_get(url, timeout=timeout, max_bytes=1024 * 1024).decode("utf-8", "ignore"))
    except Exception:
        return items
    for j in data.get("jobs") or []:
        title = str(j.get("title") or "").strip()
        job_url = str(j.get("absolute_url") or "").strip()
        if not title or not job_url.startswith("http"):
            continue
        loc = str((j.get("location") or {}).get("name") or "USA/Global").strip()
        updated = str(j.get("updated_at") or "")[:10]
        region = _infer_region(f"{loc} {title}")
        items.append({
            "title": title,
            "organization": board["org"],
            "location": loc,
            "region": region,
            "category": "产业界",
            "source_name": f"{board['org']} Careers (Greenhouse)",
            "published_at": updated,
            "summary": f"{board['org']}（{board['focus']}）公开招聘岗位：{title}，工作地点：{loc}。",
            "url": job_url,
        })
    return items


def _fetch_lever_jobs(board: dict[str, str], timeout: int = 8) -> list[dict[str, Any]]:
    url = f"https://api.lever.co/v0/postings/{board['slug']}?mode=json"
    items: list[dict[str, Any]] = []
    try:
        data = json.loads(_http_get(url, timeout=timeout, max_bytes=1024 * 1024).decode("utf-8", "ignore"))
    except Exception:
        return items
    if not isinstance(data, list):
        return items
    for j in data:
        title = str(j.get("text") or "").strip()
        job_url = str(j.get("hostedUrl") or j.get("applyUrl") or "").strip()
        if not title or not job_url.startswith("http"):
            continue
        cats = j.get("categories") or {}
        loc = str(cats.get("location") or "USA/Global").strip()
        team = str(cats.get("team") or cats.get("department") or "").strip()
        desc = _clean_html(j.get("descriptionPlain") or j.get("description") or "", max_len=200)
        created_ms = j.get("createdAt")
        pub = ""
        if isinstance(created_ms, (int, float)) and created_ms > 0:
            pub = datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        region = _infer_region(f"{loc} {title}")
        items.append({
            "title": title,
            "organization": board["org"],
            "location": loc,
            "region": region,
            "category": "产业界",
            "source_name": f"{board['org']} Careers (Lever)",
            "published_at": pub,
            "summary": desc or f"{board['org']}（{board['focus']}，{team}）公开招聘：{title}。",
            "url": job_url,
        })
    return items


def _fetch_ashby_jobs(board: dict[str, str], timeout: int = 8) -> list[dict[str, Any]]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board['slug']}"
    items: list[dict[str, Any]] = []
    try:
        data = json.loads(_http_get(url, timeout=timeout, max_bytes=1024 * 1024).decode("utf-8", "ignore"))
    except Exception:
        return items
    for j in data.get("jobs") or []:
        title = str(j.get("title") or "").strip()
        job_url = str(j.get("jobUrl") or j.get("applyUrl") or "").strip()
        if not title or not job_url.startswith("http"):
            continue
        loc = str(j.get("location") or "USA/Global").strip()
        dept = str(j.get("department") or j.get("team") or "").strip()
        pub = str(j.get("publishedAt") or "")[:10]
        desc = _clean_html(j.get("descriptionPlain") or "", max_len=200)
        region = _infer_region(f"{loc} {title}")
        items.append({
            "title": title,
            "organization": board["org"],
            "location": loc,
            "region": region,
            "category": "产业界",
            "source_name": f"{board['org']} Careers (Ashby)",
            "published_at": pub,
            "summary": desc or f"{board['org']}（{board['focus']}，{dept}）公开招聘：{title}。",
            "url": job_url,
        })
    return items


def _fetch_gaoxiaojob_column(col_cfg: dict[str, str], category: str, timeout: int = 8) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        raw = _http_get(col_cfg["url"], timeout=timeout, max_bytes=400 * 1024).decode("utf-8", "ignore")
    except Exception:
        return items
    matches = re.findall(
        r'<a[^>]+href="(https?://www\.gaoxiaojob\.com/announcement/detail/[^"]+|/announcement/detail/[^"]+)"[^>]*>([^<]{8,120})</a>',
        raw,
    )
    seen_urls: set[str] = set()
    for href, title_raw in matches:
        link = f"https://www.gaoxiaojob.com{href}" if href.startswith("/") else href
        if link in seen_urls:
            continue
        seen_urls.add(link)
        title = _clean_html(title_raw, max_len=120)
        if not title:
            continue
        # Heuristic org extraction from leading Chinese institution name
        org_m = re.match(r"^([\u4e00-\u9fffA-Za-z0-9（）()]{4,28}?(?:研究院|研究所|大学|学院|实验室|中心|集团|公司))", title)
        org = org_m.group(1) if org_m else col_cfg["name"]
        items.append({
            "title": title,
            "organization": org,
            "location": "中国",
            "region": "国内",
            "category": category,
            "source_name": col_cfg["name"],
            "published_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d"),
            "summary": f"国内公开招聘公告（来源：{col_cfg['name']}）：{title}",
            "url": link,
        })
    return items


def _score_job_relevance(job: dict[str, Any], focus: str) -> int:
    hay = f"{job.get('title', '')} {job.get('organization', '')} {job.get('summary', '')}".lower()
    kws = _INDUSTRY_RND_KEYWORDS if focus == "industry" else _ACADEMIC_KEYWORDS
    score = sum(1 for kw in kws if kw in hay)
    # Slight penalty for non-R&D corporate admin roles in industry track
    if focus == "industry":
        for non_rnd in ("accountant", "recruiter", "paralegal", "receptionist", "janitor", "driver", "payroll", "旅游", "政务"):
            if non_rnd in hay:
                score -= 3
    return score


def _load_seen_urls(seen_path: Path, account_key: str, cooldown_days: int = 14) -> set[str]:
    if not seen_path.is_file():
        return set()
    try:
        data = json.loads(seen_path.read_text(encoding="utf-8"))
        acc_map = (data.get("accounts") or {}).get(account_key) or {}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cooldown_days)).strftime("%Y-%m-%d")
        return {u for u, dt in acc_map.items() if isinstance(dt, str) and dt >= cutoff}
    except Exception:
        return set()


def _save_seen_urls(seen_path: Path, account_key: str, urls: list[str]) -> None:
    if not urls:
        return
    try:
        data: dict[str, Any] = {"accounts": {}}
        if seen_path.is_file():
            try:
                loaded = json.loads(seen_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                pass
        accounts = data.setdefault("accounts", {})
        acc_map = accounts.setdefault(account_key, {})
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%d")
        acc_map = {u: dt for u, dt in acc_map.items() if isinstance(dt, str) and dt >= cutoff}
        for u in urls:
            acc_map[u] = today
        accounts[account_key] = acc_map
        seen_path.parent.mkdir(parents=True, exist_ok=True)
        seen_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def record_seen_job_urls(
    account_key: str,
    urls: list[str],
    *,
    seen_path: Path = DEFAULT_SEEN_PATH,
) -> None:
    """Persist canonicalized job URLs after a draft is actually accepted/saved."""
    cleaned = [_clean_job_url(u) for u in urls if isinstance(u, str) and u.strip()]
    if cleaned:
        _save_seen_urls(seen_path, account_key, cleaned)


def _select_balanced_jobs(
    candidates: list[dict[str, Any]],
    *,
    focus: str,
    count: int = 10,
    seen_urls: set[str] | None = None,
    max_per_org: int = 2,
) -> list[dict[str, Any]]:
    seen_urls = seen_urls or set()
    # Deduplicate by canonical URL (strip tracking params before seen_urls check)
    norm_seen = {_clean_job_url(u) for u in seen_urls if u}
    deduped: list[dict[str, Any]] = []
    url_seen: set[str] = set()
    for job in candidates:
        u = _clean_job_url(str(job.get("url") or "").strip())
        if not u or u in url_seen:
            continue
        url_seen.add(u)
        j = dict(job)
        j["url"] = u
        j["_score"] = _score_job_relevance(j, focus)
        j["_fresh"] = 0 if u in norm_seen else 1
        deduped.append(j)

    # Sort: unseen first, then relevance score desc, then published_at desc
    deduped.sort(
        key=lambda x: (x["_fresh"], x["_score"], str(x.get("published_at") or "")),
        reverse=True,
    )

    domestic = [j for j in deduped if j.get("region") == "国内"]
    overseas = [j for j in deduped if j.get("region") != "国内"]

    # Target mix: ~4 domestic + ~6 overseas for academic; ~3 domestic + ~7 overseas for industry
    target_dom = min(len(domestic), 4 if focus == "academic" else 3)
    selected: list[dict[str, Any]] = []
    org_counts: dict[str, int] = {}
    selected_urls: set[str] = set()

    def _try_add(pool: list[dict[str, Any]], limit: int) -> None:
        added = 0
        for job in pool:
            if len(selected) >= count or added >= limit:
                break
            u = job["url"]
            org_key = str(job.get("organization") or "").strip().lower()
            if u in selected_urls:
                continue
            if org_counts.get(org_key, 0) >= max_per_org:
                continue
            selected.append(job)
            selected_urls.add(u)
            org_counts[org_key] = org_counts.get(org_key, 0) + 1
            added += 1

    _try_add(domestic, target_dom)
    _try_add(overseas, count - len(selected))
    # Fill any remainder from whichever pool still has candidates
    if len(selected) < count:
        _try_add(deduped, count - len(selected))
    # Final relaxed pass (ignore org cap if pool is tiny)
    if len(selected) < count:
        for job in deduped:
            if len(selected) >= count:
                break
            if job["url"] not in selected_urls:
                selected.append(job)
                selected_urls.add(job["url"])

    result: list[dict[str, Any]] = []
    for idx, job in enumerate(selected[:count], start=1):
        clean = {k: v for k, v in job.items() if not k.startswith("_")}
        clean["url"] = _clean_job_url(clean.get("url", ""))
        clean["index"] = idx
        result.append(clean)
    return result


def harvest_live_job_postings(
    account_key: str,
    *,
    count: int = 10,
    timeout: int = 8,
    seen_path: Path = DEFAULT_SEEN_PATH,
    record_seen: bool = True,
) -> list[dict[str, Any]]:
    """Fetch `count` real, live job postings tailored to the Official Account.

    - `guoke_lowcarbon` -> industry focus (`focus="industry"`)
    - `research_subscription` -> academic focus (`focus="academic"`)
    """
    focus = "industry" if "guoke" in (account_key or "").lower() else "academic"
    tasks: list[tuple[Any, tuple[Any, ...]]] = []

    if focus == "academic":
        for src in _ACADEMIC_RSS_SOURCES:
            tasks.append((_fetch_rss_jobs, (src, timeout)))
        for col in _GAOXIAOJOB_COLUMNS["academic"]:
            tasks.append((_fetch_gaoxiaojob_column, (col, "学术界", timeout)))
    else:
        for board in _INDUSTRY_GREENHOUSE_BOARDS:
            tasks.append((_fetch_greenhouse_jobs, (board, timeout)))
        for board in _INDUSTRY_LEVER_BOARDS:
            tasks.append((_fetch_lever_jobs, (board, timeout)))
        for board in _INDUSTRY_ASHBY_BOARDS:
            tasks.append((_fetch_ashby_jobs, (board, timeout)))
        for src in _INDUSTRY_RSS_SOURCES:
            tasks.append((_fetch_rss_jobs, (src, timeout)))
        for col in _GAOXIAOJOB_COLUMNS["industry"]:
            tasks.append((_fetch_gaoxiaojob_column, (col, "产业界", timeout)))

    raw_jobs: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=14) as pool:
        futures = [pool.submit(fn, *args) for fn, args in tasks]
        for fut in as_completed(futures):
            try:
                raw_jobs.extend(fut.result() or [])
            except Exception:
                continue

    if not raw_jobs:
        return []

    seen_urls = _load_seen_urls(seen_path, account_key)
    selected = _select_balanced_jobs(raw_jobs, focus=focus, count=count, seen_urls=seen_urls)
    if record_seen and selected:
        _save_seen_urls(seen_path, account_key, [j["url"] for j in selected])
    return selected
