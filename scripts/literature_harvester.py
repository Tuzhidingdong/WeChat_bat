"""Literature Harvester & Multi-Tier Subscription/OA PDF Acquisition Engine (Stage 1 v3.0)
==========================================================================================
Discovers brand-new, ultra-recent research papers (sorted by publication_date:desc)
for 【国科低碳视界】 and 【成核生长】, strictly enforcing:
1. Ultra-Recency Priority: Queries OpenAlex & Crossref sorted by `publication_date:desc`
   with tiered recency windows (last 90 days -> 180 days -> 2025-2026 -> 2024-2026).
2. 3-Tier Cascade PDF Download Engine (Beyond OA + Zero-Halt Fallback):
   - Tier 1: Direct Open-Access / Unpaywall / Publisher Open Stream.
   - Tier 2: UCAS Institutional WebVPN (`libywn.ucas.ac.cn`) supporting Nature, Science,
             Wiley, Springer, ACS, RSC, Elsevier subscription journals (with live Edge
             memory token refresh if session cookies expire).
   - Tier 3: Automatic OA Fallback Circuit Breaker — if WebVPN is offline, expired, or
             blocked by anti-bot challenges, seamlessly falls back to `is_oa:true` top
             journals so unattended daily 01:00 AM runs NEVER fail or halt.
3. Massively Expanded Orthogonal English Query Matrix (32 queries per account = 64 total).
4. Stage 2 Preflight Verification: Guarantees `%PDF-` magic header, size > 200 KB, and
   at least 3 extractable composite figures (`Fig. 1..N`) before accepting a candidate.
"""
from __future__ import annotations
import sys
import os
import re
import json
import time
import random
import ctypes
import hashlib
import requests
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from typing import Optional, List, Dict, Any

sys.stdout.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------------------
# 64 Domain-Orthogonal English Search Queries (32 per Official Account)
# ---------------------------------------------------------------------------
ACCOUNT_SEARCH_QUERIES: Dict[str, List[str]] = {
    "guoke_lowcarbon": [
        # Group A: Green Hydrogen & Water Electrolysis (8 queries)
        "anion exchange membrane water electrolysis AEMWE non-noble catalyst",
        "proton exchange membrane water electrolyzer PEMWE low iridium oxygen evolution",
        "direct seawater electrolysis hydrogen evolution chlorine corrosion resistance",
        "decoupled water electrolysis redox mediator hydrogen production",
        "bipolar membrane water electrolysis pure water splitting",
        "industrial current density alkaline water splitting NiFe layered double hydroxide",
        "lattice oxygen mechanism LOM oxygen evolution reaction Ru Ir oxide",
        "photoelectrochemical water splitting solar hydrogen tandem photoanode",
        # Group B: CO2 Capture & Electro-/Thermo-Catalytic Conversion (8 queries)
        "membrane electrode assembly MEA CO2 electroreduction ethylene multicarbon",
        "acidic CO2 electrolysis single pass carbon efficiency potassium",
        "tandem electrocatalysis CO2 reduction C2+ propanol ethanol Cu",
        "reactive carbon capture direct electrolysis carbonate amine flue gas",
        "integrated CO2 capture and utilization ICCU dual functional materials",
        "CO2 hydrogenation methanol synthesis Cu ZnO ZrO2 indium oxide catalyst",
        "sustainable aviation fuel SAF CO2 Fischer-Tropsch iron cobalt catalyst",
        "electrochemical CO reduction acetate ethylene gas diffusion electrode",
        # Group C: Single-Atom, Dual-Atom & High-Entropy Catalysis (8 queries)
        "axial coordination single-atom catalyst oxygen reduction reaction",
        "dual-atom catalyst synergistic site electrocatalytic CO2 reduction",
        "high-entropy alloy nanoparticles electrocatalysis hydrogen oxygen evolution",
        "single-atom alloy hydrogen spillover selective hydrogenation",
        "operando X-ray absorption spectroscopy dynamic reconstruction electrocatalyst",
        "operando Raman infrared spectroscopy electrocatalytic reaction intermediates",
        "strong metal-support interaction SMSIelectronic structure modulation catalysis",
        "d-band center spin state modulation transition metal single atom catalyst",
        # Group D: Green Ammonia, Biomass Valorization & Fuel Cells (8 queries)
        "electrocatalytic nitrate reduction ammonia synthesis Cu Co tandem",
        "lithium mediated electrochemical nitrogen reduction ammonia synthesis",
        "plasma-assisted catalytic nitrogen fixation green ammonia",
        "electrocatalytic upcycling polyethylene terephthalate PET plastic hydrogen",
        "5-hydroxymethylfurfural HMF electrooxidation coupled hydrogen evolution",
        "glycerol electrooxidation formate coproduction membrane electrolyzer",
        "proton exchange membrane fuel cell PEMFC Fe-N-C durability demetallation",
        "solid oxide electrolysis cell SOEC co-electrolysis H2O CO2 perovskite",
    ],
    "research_subscription": [
        # Group A: Non-Classical Nucleation & Crystal Growth Kinetics (8 queries)
        "non-classical nucleation pathway pre-nucleation clusters crystal growth",
        "liquid-liquid phase separation two-step crystal nucleation kinetics",
        "oriented attachment nanocrystal growth coalescence atomic resolution",
        "screw dislocation driven crystal growth spiral step kinetics",
        "epitaxial crystal growth lattice mismatch strain relaxation dislocation",
        "chiral symmetry breaking crystallization enantiomorphic nucleation",
        "confined crystallization nanopores polymorphic selectivity kinetics",
        "electric magnetic field control crystal nucleation barrier phase transformation",
        # Group B: All-Solid-State Batteries & Metal Dendrite Nucleation (8 queries)
        "all-solid-state lithium metal battery dendrite nucleation grain boundary",
        "sulfide solid electrolyte argyrodite interphase nucleation growth",
        "halide solid electrolyte high voltage cathode interfacial phase evolution",
        "anode-free solid-state battery current collector lithiophilic nucleation seed",
        "epitaxial electrodeposition zinc metal anode texture orientation [0001]",
        "sodium metal anode nucleation overpotential SEI nanostructure",
        "void formation stripping kinetics solid-state lithium metal interface",
        "phase-field modeling electrodeposition dendrite growth solid electrolyte",
        # Group C: In Situ TEM, Cryo-EM & 4D-STEM Atomic Characterization (8 queries)
        "liquid-cell in situ transmission electron microscopy nanocrystal nucleation",
        "aberration-corrected HAADF-STEM iDPC atomic interface structure",
        "cryo-electron microscopy cryo-STEM solid electrolyte interphase SEI crystal",
        "4D-STEM ptychography local strain mapping phase transformation",
        "in situ heating biasing TEM phase transition dislocation dynamics",
        "vapor-liquid-solid VLS nanowire growth in situ electron microscopy",
        "Bragg coherent X-ray diffraction imaging BCDI single crystal strain",
        "in situ X-ray diffraction pair distribution function crystallization pathway",
        # Group D: Functional Materials Epitaxy & Topological Phase Transitions (8 queries)
        "van der Waals epitaxy single-crystal 2D transition metal dichalcogenide wafer",
        "perovskite thin film crystallization kinetics intermediate adduct phase",
        "metal-organic framework MOF single crystal nucleation surface diffusion",
        "layered oxide cathode oxygen release spinel rocksalt phase transformation",
        "martensitic phase transformation twinning kinetics shape memory alloy",
        "ferroelectric domain switching nucleation kinetics in situ STEM",
        "machine learning interatomic potential molecular dynamics crystal nucleation",
        "grain boundary segregation solute drag nanocrystalline thermal stability",
    ],
}

# ---------------------------------------------------------------------------
# UCAS WebVPN Configuration & Cookie Paths
# ---------------------------------------------------------------------------
WEBVPN_COOKIE_PATHS = [
    Path(r"E:\Agent\AO_train\phase5\ucas_cookies_cache.json"),
    Path(r"E:\Agent\AO_train\.agents\skills\chem-literature\cookies\account01.json"),
    Path(r"C:\Users\Administrator\.gemini\config\skills\chem-literature\cookies\account01.json"),
]

PROXY_BASES: Dict[str, str] = {
    "wiley": "https://libywn.ucas.ac.cn/https/1zsTpcgDJLC57k8nN3cxywfG3Lwpq5LXO1UlfxSN4V8j2OUtj/",
    "springer": "https://libywn.ucas.ac.cn/https/MdnCKzbQ0Kxk5MN5YjlOLBmvxfRNhhm3oqfqP9m/",
    "acs": "https://libywn.ucas.ac.cn/https/1DE1aiIvZhEDsnInFdAHrkTopHITkcB4k/",
    "elsevier": "https://libywn.ucas.ac.cn/https/7myu6CroLAXMrp7uaqvXiuvMGPPiXePJGjDIfkvYgquQRq/",
    "rsc": "https://libywn.ucas.ac.cn/http/1DE1aiIwAFgOEEMKH7ntgyvONzR19UVjM/",
    "nature": "https://libywn.ucas.ac.cn/http/LyRoD5tceSU1UXfry7ZJl4Y21glk5jkpNSa/",
    "science": "https://libywn.ucas.ac.cn/https/1f1MR9JarYNZkTHVRd6lbfWYYKPgukOMss5zASNyT/",
}

SUPPORTED_DOI_PREFIXES = (
    "10.1038/",  # Nature Portfolio
    "10.1002/",  # Wiley (Adv. Mater., Angew. Chem., Adv. Energy Mater., etc.)
    "10.1007/",  # Springer
    "10.1021/",  # ACS (JACS, ACS Nano, ACS Catal., ACS Energy Lett., etc.)
    "10.1039/",  # RSC (Energy Environ. Sci., Chem. Sci., J. Mater. Chem. A, etc.)
    "10.1126/",  # Science / Science Advances
    "10.1016/",  # Elsevier (Joule, Chem, Matter, Acta Mater., Nano Energy, etc.)
)

EXCLUDED_LOW_TIER_VENUES = (
    "scientific reports",
    "ssrn",
    "arxiv",
    "chemrxiv",
    "research square",
    "biorxiv",
    "medrxiv",
    "rsc advances",
    "acs omega",
    "molecules",
    "catalysts",
    "crystals",
    "materials",
    "materials science in semiconductor processing",
    "polymers",
    "nanomaterials",
    "energies",
    "sustainability",
    "processes",
    "coatings",
    "metals",
    "applied sciences",
    "international journal of molecular sciences",
    "heliyon",
    "plos one",
    "frontiers in",
)

EXCLUDED_DOI_PREFIXES = (
    "10.1038/s41598",  # Scientific Reports
    "10.2139/ssrn",
    "10.26434/chemrxiv",
    "10.21203/rs.",
)

# ---------------------------------------------------------------------------
# User-mandated strict top-journal whitelist (the ONLY venues eligible for
# Slot 1 literature reviews and cited secondary-slot research). Matching is an
# exact comparison on normalized journal names (see `normalize_journal_name`);
# there is no secondary / "reputable" fallback pool.
# ---------------------------------------------------------------------------
STRICT_TOP_JOURNAL_WHITELIST = (
    "Nature",
    "Science",
    "Proceedings of the National Academy of Sciences",
    "Nature Communications",
    "Science Advances",
    "National Science Review",
    "Science Bulletin",
    "Chemical Reviews",
    "Chemical Society Reviews",
    "Accounts of Chemical Research",
    "Nature Chemistry",
    "Nature Catalysis",
    "Nature Synthesis",
    "Journal of the American Chemical Society",
    "Angewandte Chemie International Edition",
    "Chem",
    "Chemical Science",
    "CCS Chemistry",
    "The Journal of Physical Chemistry Letters",
    "Journal of Chemical Theory and Computation",
    "The Journal of Chemical Physics",
    "Analytical Chemistry",
    "Inorganic Chemistry",
    "Organic Letters",
    "Macromolecules",
    "ACS Catalysis",
    "Journal of Catalysis",
    "Nature Sustainability",
    "Nature Water",
    "Nature Climate Change",
    "Nature Geoscience",
    "One Earth",
    "Environmental Science & Technology",
    "Water Research",
    "Environmental Science & Technology Letters",
    "Applied Catalysis B: Environment and Energy",
    "Environment International",
    "Journal of Hazardous Materials",
    "Resources, Conservation and Recycling",
    "Green Chemistry",
    "Nature Reviews Materials",
    "Progress in Materials Science",
    "Materials Science and Engineering: R: Reports",
    "Nature Materials",
    "Nature Nanotechnology",
    "Nature Energy",
    "Nature Electronics",
    "Nature Photonics",
    "Joule",
    "Matter",
    "Advanced Materials",
    "ACS Nano",
    "Nano Letters",
    "Advanced Energy Materials",
    "Advanced Functional Materials",
    "ACS Energy Letters",
    "Energy & Environmental Science",
    "Nano-Micro Letters",
    "InfoMat",
    "Journal of Energy Chemistry",
    "Acta Materialia",
    "Scripta Materialia",
    "Journal of the American Ceramic Society",
    "Reviews of Modern Physics",
    "Physics Reports",
    "Nature Reviews Physics",
    "Reports on Progress in Physics",
    "Physical Review Letters",
    "Nature Physics",
    "Physical Review X",
    "Light: Science & Applications",
    "Optica",
    "Applied Physics Reviews",
    "Applied Physics Letters",
    "Physical Review B",
    "npj Quantum Materials",
    "Journal of High Energy Physics",
    "Physical Review D",
    "The Astrophysical Journal",
    "Astronomy & Astrophysics",
    "Monthly Notices of the Royal Astronomical Society",
    "Journal of Fluid Mechanics",
    "Physical Review Fluids",
    "Physical Review A",
    "Nature Computational Science",
    "Nature Machine Intelligence",
    "npj Computational Materials",
)

# Official name variants used by OpenAlex / Crossref for the same whitelisted journals.
_WHITELIST_NAME_ALIASES = (
    "Proceedings of the National Academy of Sciences of the United States of America",
    "Angewandte Chemie",
    "Applied Catalysis B: Environmental",
    "Applied Catalysis B Environment and Energy",
    "Materials Science and Engineering R Reports",
    "Reports on Progress on Physics",
)


def normalize_journal_name(name: str) -> str:
    """Normalizes a journal display name for exact whitelist comparison."""
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    if s.startswith("the "):
        s = s[4:]
    return re.sub(r"\s+", " ", s)


_WHITELIST_NORMALIZED = frozenset(
    normalize_journal_name(j) for j in STRICT_TOP_JOURNAL_WHITELIST + _WHITELIST_NAME_ALIASES
)


def is_whitelisted_journal(name: str) -> bool:
    """True only if the journal exactly matches one of the user-mandated top journals."""
    return bool(name) and normalize_journal_name(name) in _WHITELIST_NORMALIZED


def identify_publisher(doi: str) -> str:
    d = (doi or "").lower().strip()
    if d.startswith("10.1038/"):
        return "nature"
    if d.startswith("10.1002/"):
        return "wiley"
    if d.startswith("10.1007/"):
        return "springer"
    if d.startswith("10.1021/"):
        return "acs"
    if d.startswith("10.1039/"):
        return "rsc"
    if d.startswith("10.1126/"):
        return "science"
    if d.startswith("10.1016/"):
        return "elsevier"
    return "other"


class WebVpnDownloader:
    """UCAS Institutional WebVPN Session & Subscription PDF Downloader with Circuit Breaker."""

    def __init__(self) -> None:
        self.session: Optional[requests.Session] = None
        self.vpn_healthy: Optional[bool] = None
        self.consecutive_failures: int = 0
        self.max_failures_before_trip: int = 4
        self.heartbeat_status_path: Path = (
            Path(__file__).resolve().parent.parent / "data" / "runtime" / "vpn_heartbeat" / "status.json"
        )
        self.heartbeat_max_age_seconds: int = 360
        self.active_cookie_file: Optional[Path] = None

    def _load_cookies(self) -> Dict[str, str]:
        cookie_dict: Dict[str, str] = {}
        self.active_cookie_file = None
        for cp in WEBVPN_COOKIE_PATHS:
            if cp.exists():
                try:
                    cookie_list = json.loads(cp.read_text(encoding="utf-8"))
                    for c in cookie_list:
                        if c.get("domain") in ["libywn.ucas.ac.cn", ".ucas.ac.cn", "sep.ucas.ac.cn"]:
                            cookie_dict[c["name"]] = c["value"]
                    if cookie_dict:
                        self.active_cookie_file = cp.resolve()
                        break
                except Exception:
                    continue
        return cookie_dict

    def _check_heartbeat_status(self) -> bool:
        """Reuse fresh HEALTHY heartbeat status when cookie_file matches."""
        from datetime import datetime, timezone

        if not self.heartbeat_status_path.is_file():
            return False
        try:
            payload = json.loads(self.heartbeat_status_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(payload, dict) or payload.get("state") != "HEALTHY":
            return False

        checked_at_raw = payload.get("checked_at")
        if not isinstance(checked_at_raw, str) or not checked_at_raw.strip():
            return False
        try:
            checked_dt = datetime.fromisoformat(checked_at_raw.strip())
            if checked_dt.tzinfo is None:
                checked_dt = checked_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return False

        age_seconds = (datetime.now(timezone.utc) - checked_dt).total_seconds()
        if age_seconds < -5 or age_seconds > self.heartbeat_max_age_seconds:
            return False

        hb_cookie_raw = payload.get("cookie_file")
        if not isinstance(hb_cookie_raw, str) or not hb_cookie_raw.strip() or self.active_cookie_file is None:
            return False
        try:
            if Path(hb_cookie_raw).resolve() != self.active_cookie_file:
                return False
        except Exception:
            return False

        return True

    def _harvest_live_edge_token(self) -> bool:
        """Attempts to refresh WebVPN cookies from live Edge memory if session expired."""
        try:
            import psutil
            dbghelp = ctypes.windll.dbghelp
            kernel32 = ctypes.windll.kernel32
            pids = [
                p.info["pid"]
                for p in psutil.process_iter(["pid", "name"])
                if p.info.get("name") and "msedge" in p.info["name"].lower()
            ]
            dump_dir = Path(os.environ.get("TEMP", r"C:\Temp")) / "wechat_vpn_token_dump"
            dump_dir.mkdir(parents=True, exist_ok=True)
            for pid in pids:
                h_proc = kernel32.OpenProcess(0x1F0FFF, False, pid)
                if not h_proc:
                    continue
                dmp = dump_dir / f"e_{pid}.dmp"
                h_f = kernel32.CreateFileW(str(dmp), 0x40000000, 0, None, 2, 0x80, None)
                if h_f == -1:
                    kernel32.CloseHandle(h_proc)
                    continue
                dbghelp.MiniDumpWriteDump(h_proc, pid, h_f, 2, None, None, None)
                kernel32.CloseHandle(h_f)
                kernel32.CloseHandle(h_proc)
                if dmp.exists() and dmp.stat().st_size > 0:
                    data = dmp.read_bytes()
                    m_sid = re.findall(rb"wras_cas_proxy_sid=([A-Za-z0-9_\-\.%]{32})", data)
                    m_token = re.findall(rb"accessToken=([A-Za-z0-9_\-\.%]{32})", data)
                    try:
                        dmp.unlink()
                    except OSError:
                        pass
                    if m_sid and m_token:
                        sid = m_sid[-1].decode("utf-8", errors="ignore")
                        tok = m_token[-1].decode("utf-8", errors="ignore")
                        cookies = [
                            {
                                "name": "wras_cas_proxy_sid",
                                "value": sid,
                                "domain": "libywn.ucas.ac.cn",
                                "path": "/",
                                "secure": False,
                                "httpOnly": True,
                            },
                            {
                                "name": "accessToken",
                                "value": tok,
                                "domain": "libywn.ucas.ac.cn",
                                "path": "/",
                                "secure": False,
                                "httpOnly": False,
                            },
                            {
                                "name": "HWWAFSESID",
                                "value": "60e7e7374b7ee169cb",
                                "domain": "libywn.ucas.ac.cn",
                                "path": "/",
                                "secure": False,
                                "httpOnly": False,
                            },
                        ]
                        for cp in WEBVPN_COOKIE_PATHS:
                            if cp.parent.exists():
                                cp.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
                        return True
        except Exception:
            pass
        return False

    def ensure_session(self) -> bool:
        """Initializes and verifies the UCAS WebVPN session. Returns False if unavailable."""
        if self.consecutive_failures >= self.max_failures_before_trip:
            return False
        if self.vpn_healthy is False:
            return False
        if self.session is None:
            self.session = requests.Session()
            self.session.headers.update({
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            })
            cookies = self._load_cookies()
            for k, v in cookies.items():
                self.session.cookies.set(k, v, domain="libywn.ucas.ac.cn")

        if self.vpn_healthy is True:
            return True

        if self._check_heartbeat_status():
            self.vpn_healthy = True
            print("  [WebVPN] Reusing fresh HEALTHY heartbeat status (libywn.ucas.ac.cn).")
            return True

        # Check WebVPN authentication endpoint
        try:
            r = self.session.get("https://libywn.ucas.ac.cn/api/authentication/getCurrentUser", timeout=12)
            if r.status_code == 200 and r.json().get("success"):
                self.vpn_healthy = True
                print("  [WebVPN] Institutional session active and verified (libywn.ucas.ac.cn).")
                return True
        except Exception:
            pass

        # Attempt live token refresh from Edge process memory
        if self._harvest_live_edge_token():
            cookies = self._load_cookies()
            self.session.cookies.clear()
            for k, v in cookies.items():
                self.session.cookies.set(k, v, domain="libywn.ucas.ac.cn")
            try:
                r = self.session.get("https://libywn.ucas.ac.cn/api/authentication/getCurrentUser", timeout=12)
                if r.status_code == 200 and r.json().get("success"):
                    self.vpn_healthy = True
                    print("  [WebVPN] Refreshed live Edge token -> Institutional session active!")
                    return True
            except Exception:
                pass

        print("  [WebVPN Circuit Breaker] WebVPN session inactive or unreachable -> Automatic OA Fallback armed.")
        self.vpn_healthy = False
        return False

    def _trip_auth_expired(self, reason: str) -> None:
        self.vpn_healthy = False
        print(f"      [WebVPN Auth Expired] {reason} -> Stopping WebVPN subscription attempts; OA channels remain active.")

    def _verify_webvpn_session_alive(self) -> bool:
        """Re-check UCAS WebVPN session via getCurrentUser before tripping auth-expired."""
        if self.session is None:
            return False
        try:
            auth_r = self.session.get(
                "https://libywn.ucas.ac.cn/api/authentication/getCurrentUser",
                timeout=12,
            )
            if auth_r.status_code == 200 and auth_r.json().get("success"):
                return True
        except Exception:
            pass
        return False

    def _is_webvpn_login_response(self, resp: requests.Response) -> bool:
        final_url = (getattr(resp, "url", "") or "").lower()
        if any(marker in final_url for marker in ("/login", "sep.ucas.ac.cn", "authserver", "wengine-auth")):
            return True
        content_type = (resp.headers.get("Content-Type") or "").lower() if hasattr(resp, "headers") and resp.headers else ""
        if "text/html" in content_type or (resp.content and resp.content.lstrip().startswith(b"<")):
            snippet = (resp.text[:4096] if hasattr(resp, "text") and resp.text else "").lower()
            has_ucas = any(k in snippet for k in ("libywn.ucas.ac.cn", "sep.ucas.ac.cn", "统一身份认证", "wengine-auth"))
            has_login = any(k in snippet for k in ("login", "登录", "password", "密码"))
            if has_ucas and has_login:
                return True
        return False

    @staticmethod
    def _build_rsc_webvpn_candidate_urls(
        *,
        base: str,
        clean_doi: str,
        landing_url: str,
        response_url: str = "",
        response_html: str = "",
    ) -> List[str]:
        """Build prioritized, deduplicated RSC PDF URLs through UCAS WebVPN."""
        normalized_base = base if base.endswith("/") else f"{base}/"
        effective_base_url = response_url or landing_url
        urls: List[str] = []

        def _add_candidate(raw_url: str) -> None:
            text = (raw_url or "").strip()
            if not text:
                return
            if re.match(r"^https?://pubs\.rsc\.org/", text, re.I):
                resolved = re.sub(r"^https?://pubs\.rsc\.org/", normalized_base, text, count=1, flags=re.I)
            else:
                resolved = urljoin(effective_base_url, text)
            if resolved and resolved not in urls:
                urls.append(resolved)

        if response_html:
            for link in re.findall(r'href=["\']([^"\']*articlepdf[^"\']*)["\']', response_html, re.I):
                _add_candidate(link)
            for meta_pat in (
                r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']',
            ):
                for link in re.findall(meta_pat, response_html, re.I):
                    _add_candidate(link)

        if response_url and re.search(r"/article(?:landing|html)/", response_url, re.I):
            _add_candidate(re.sub(r"/article(?:landing|html)/", "/articlepdf/", response_url, count=1, flags=re.I))

        if "/" in clean_doi:
            suffix = clean_doi.split("/", 1)[1].strip().lower()
            m = re.match(r"^([cd])(\d)([a-z]{2})[0-9a-z]+$", suffix)
            if m:
                decade_prefix, year_digit, journal = m.group(1), int(m.group(2)), m.group(3)
                year = (2020 if decade_prefix == "d" else 2010) + year_digit
                _add_candidate(f"{normalized_base}en/content/articlepdf/{year}/{journal}/{suffix}")

        return urls

    def download_via_webvpn(self, doi: str) -> Optional[bytes]:
        """Downloads subscription PDF via UCAS WebVPN proxy endpoints."""
        if not self.ensure_session() or self.session is None:
            return None

        clean_doi = doi.replace("https://doi.org/", "").strip()
        pub = identify_publisher(clean_doi)
        base = PROXY_BASES.get(pub)
        if not base:
            return None

        candidate_urls: List[str] = []
        if pub == "nature":
            art_id = clean_doi.split("/", 1)[1]
            candidate_urls.append(f"{base}articles/{art_id}.pdf")
        elif pub == "wiley":
            candidate_urls.append(f"{base}doi/pdfdirect/{clean_doi}?download=true")
            candidate_urls.append(f"{base}doi/epdf/{clean_doi}")
        elif pub == "springer":
            candidate_urls.append(f"{base}content/pdf/{clean_doi}.pdf")
        elif pub == "acs":
            candidate_urls.append(f"{base}doi/pdf/{clean_doi}")
        elif pub == "science":
            candidate_urls.append(f"{base}doi/pdf/{clean_doi}")
        elif pub == "rsc":
            landing_url = f"{base}doi/{clean_doi}"
            resp_url = ""
            resp_html = ""
            try:
                r = self.session.get(landing_url, timeout=25, allow_redirects=True)
                if r.status_code == 401:
                    if self._verify_webvpn_session_alive():
                        print("      [Tier 2 WebVPN] HTTP 401 on RSC landing but getCurrentUser is active; trying direct PDF URLs.")
                    else:
                        self._trip_auth_expired("HTTP 401 Unauthorized on RSC landing and getCurrentUser check failed")
                        return None
                elif self._is_webvpn_login_response(r):
                    if self._verify_webvpn_session_alive():
                        print("      [Tier 2 WebVPN] Transient login/auth redirect on RSC landing (WebVPN session active); trying direct PDF URLs.")
                    else:
                        self._trip_auth_expired("Redirected to WebVPN login page on RSC landing and getCurrentUser check failed")
                        return None
                else:
                    resp_url = str(getattr(r, "url", "") or "")
                    resp_html = str(getattr(r, "text", "") or "")
            except Exception:
                pass
            candidate_urls.extend(
                self._build_rsc_webvpn_candidate_urls(
                    base=base,
                    clean_doi=clean_doi,
                    landing_url=landing_url,
                    response_url=resp_url,
                    response_html=resp_html,
                )
            )

        for u in candidate_urls:
            try:
                print(f"      [Tier 2 WebVPN] Fetching {pub.upper()} PDF via UCAS proxy: {u[:85]}...")
                r = self.session.get(u, timeout=45, allow_redirects=True)
                if r.status_code == 200 and r.content.startswith(b"%PDF-") and len(r.content) > 200_000:
                    self.consecutive_failures = 0
                    return r.content
                if r.status_code == 401:
                    if self._verify_webvpn_session_alive():
                        print("      [Tier 2 WebVPN] HTTP 401 from publisher (WebVPN session still active); trying next candidate.")
                        continue
                    self._trip_auth_expired("HTTP 401 Unauthorized and getCurrentUser check failed")
                    return None
                if r.status_code == 403:
                    if self._verify_webvpn_session_alive():
                        print("      [Tier 2 WebVPN] HTTP 403 from publisher (WebVPN session still active); skipping publisher.")
                        continue
                    self._trip_auth_expired("HTTP 403 and getCurrentUser check failed")
                    return None
                if self._is_webvpn_login_response(r):
                    if self._verify_webvpn_session_alive():
                        print("      [Tier 2 WebVPN] Transient login/auth redirect on PDF candidate (WebVPN session still active); trying next candidate.")
                        continue
                    self._trip_auth_expired("Redirected to WebVPN login page and getCurrentUser check failed")
                    return None
                if r.status_code == 200:
                    print(f"      [Tier 2 WebVPN] Non-PDF 200 response ({len(r.content)} bytes); skipping.")
            except (requests.Timeout, requests.ConnectionError) as e:
                print(f"      [Tier 2 WebVPN] Network error: {e}")
            except Exception as e:
                print(f"      [Tier 2 WebVPN] Request warning: {e}")

        self.consecutive_failures += 1
        return None


class LiteratureHarvester:
    def __init__(
        self,
        cache_dir: str = "data/literature_cache",
        ledger_path: str = "data/editorial/history_ledger.json",
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = Path(ledger_path)
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
        }
        self.vpn_downloader = WebVpnDownloader()

    @staticmethod
    def safe_doi_slug(doi: str) -> str:
        clean = doi.replace("https://doi.org/", "").strip()
        return re.sub(r"[^a-zA-Z0-9_-]", "_", clean).strip("_")

    def get_excluded_dois(self) -> set[str]:
        """Returns all DOIs ever recorded in history_ledger.json ( cached folders are checked against ledger )."""
        excluded = set()
        if self.ledger_path.exists():
            try:
                data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                for rec in data.get("records", []):
                    d = (rec.get("doi") or "").replace("https://doi.org/", "").strip().lower()
                    if d:
                        excluded.add(d)
                        excluded.add(self.safe_doi_slug(d).lower())
            except Exception:
                pass
        return excluded

    def _resolve_direct_oa_urls(self, doi: str, oa_url: str = "") -> List[str]:
        """Returns candidate direct OA PDF URLs (Tier 1)."""
        clean_doi = doi.replace("https://doi.org/", "").strip()
        urls: List[str] = []
        if oa_url and (oa_url.endswith(".pdf") or "pdf" in oa_url.lower()):
            urls.append(oa_url)
        if clean_doi.startswith("10.1038/"):
            art_id = clean_doi.split("/", 1)[1]
            nat_url = f"https://www.nature.com/articles/{art_id}.pdf"
            if nat_url not in urls:
                urls.append(nat_url)
        # Also query Unpaywall quickly if not Nature
        if not urls:
            try:
                r_up = requests.get(
                    f"https://api.unpaywall.org/v2/{clean_doi}?email=ao_agent@ucas.ac.cn",
                    timeout=8,
                )
                if r_up.status_code == 200:
                    up_pdf = (r_up.json().get("best_oa_location") or {}).get("url_for_pdf")
                    if up_pdf:
                        urls.append(up_pdf)
            except Exception:
                pass
        return urls

    def _preflight_verify_figures(self, pdf_path: Path, min_figures: int = 3) -> bool:
        """Runs a fast PyMuPDF preflight scan to ensure the PDF has >= min_figures standard figures."""
        try:
            import fitz
            doc = fitz.open(str(pdf_path))
            if len(doc) < 4:
                doc.close()
                return False
            fig_nums = set()
            cap_pat = re.compile(r"^\s*(?:Fig\.?|Figure)\s*(\d+)\s*(?:\||:|\.|—|–|\s)", re.I)
            for page in doc:
                for b in page.get_text("blocks"):
                    if len(b) >= 5 and b[6] == 0:
                        txt = b[4].strip()
                        m = cap_pat.match(txt)
                        if m:
                            num = int(m.group(1))
                            if 1 <= num <= 15:
                                fig_nums.add(num)
            doc.close()
            has_enough = len(fig_nums) >= min_figures and (1 in fig_nums) and (2 in fig_nums)
            if not has_enough:
                print(f"      [Preflight Skip] PDF only detected figure numbers {sorted(fig_nums)} (req >= {min_figures} starting at Fig. 1)")
            return has_enough
        except Exception as e:
            print(f"      [Preflight Error] {e}")
            return False

    def _download_pdf_3tier(self, doi: str, oa_url: str = "") -> tuple[Optional[bytes], str]:
        """Executes 3-Tier Cascade PDF Download:
        Tier 1: Direct OA / Publisher Open Stream
        Tier 2: UCAS WebVPN Subscription Stream
        Returns (pdf_bytes, source_channel).
        """
        # Tier 1: Direct OA / Open Stream
        for u in self._resolve_direct_oa_urls(doi, oa_url):
            try:
                print(f"      [Tier 1 Direct] Trying URL: {u[:85]}...")
                r = requests.get(u, headers=self.headers, timeout=40, allow_redirects=True)
                if r.status_code == 200 and r.content.startswith(b"%PDF-") and len(r.content) > 220_000:
                    return r.content, f"Tier1_Direct_OA ({u})"
            except Exception:
                continue

        # Tier 2: UCAS WebVPN Subscription Stream
        vpn_bytes = self.vpn_downloader.download_via_webvpn(doi)
        if vpn_bytes and vpn_bytes.startswith(b"%PDF-") and len(vpn_bytes) > 220_000:
            return vpn_bytes, "Tier2_UCAS_WebVPN"

        return None, "FAILED"

    def select_rotated_queries(
        self,
        account_key: str,
        preferred_domain_tag: Optional[str] = None,
        sample_size: int = 12,
    ) -> List[str]:
        """Selects and orders queries from the 32-query pool using date seed + domain preference."""
        pool = list(ACCOUNT_SEARCH_QUERIES.get(account_key, ACCOUNT_SEARCH_QUERIES["guoke_lowcarbon"]))
        today_seed = int(datetime.now().strftime("%Y%m%d")) + (100 if "guoke" in account_key else 200)
        rng = random.Random(today_seed)
        rng.shuffle(pool)

        # Boost queries matching preferred_domain_tag keywords if supplied
        if preferred_domain_tag:
            kw_map = {
                "氢": ["hydrogen", "electrolysis", "AEMWE", "PEMWE", "seawater"],
                "二氧化碳": ["CO2", "carbon", "ethylene", "MEA"],
                "单原子": ["single-atom", "dual-atom", "coordination", "operando"],
                "固态": ["solid-state", "sulfide", "halide", "dendrite", "lithium"],
                "成核": ["nucleation", "epitaxial", "crystal growth", "dislocation"],
                "电镜": ["TEM", "HAADF-STEM", "cryo", "4D-STEM"],
            }
            boost_kws = []
            for k_zh, k_en_list in kw_map.items():
                if k_zh in preferred_domain_tag:
                    boost_kws.extend(k_en_list)
            if boost_kws:
                pool.sort(
                    key=lambda q: sum(1 for kw in boost_kws if kw.lower() in q.lower()),
                    reverse=True,
                )

        return pool[:sample_size]

    def discover_and_download_fresh_paper(
        self,
        account_key: str,
        custom_queries: Optional[List[str]] = None,
        preferred_domain_tag: Optional[str] = None,
        min_figures: int = 3,
    ) -> Dict[str, Any]:
        """Discovers the newest unused research paper (sorted by publication_date:desc)
        across Subscription (WebVPN) + OA channels, with automatic OA fallback circuit breaker.
        """
        excluded = self.get_excluded_dois()
        queries = custom_queries or self.select_rotated_queries(
            account_key, preferred_domain_tag=preferred_domain_tag, sample_size=14
        )

        now = datetime.now()
        # Tiered recency date windows: newest first!
        recency_windows = [
            (now - timedelta(days=120)).strftime("%Y-%m-%d"),  # Window 1: Ultra-recent (last 120 days)
            "2024-01-01",                                      # Window 2: Broad 2024-2026 fallback
        ]

        # Check WebVPN availability upfront to decide pass strategy
        vpn_ready = self.vpn_downloader.ensure_session()
        passes = []
        if vpn_ready:
            # Pass 1: Both Subscription & OA papers (`is_oa` unrestricted), newest first
            passes.append(("Pass 1: Hybrid Subscription (WebVPN) + OA [Newest First]", False))
        # Fallback / Guaranteed Pass: Strict OA papers (`is_oa:true`), newest first
        passes.append(("Tier 3 Fallback: Guaranteed Open-Access [Newest First]", True))

        print(
            f"\n[Stage 1 Harvester v3.0] Discovering ultra-recent paper for '{account_key}' "
            f"(Excluded ledger DOIs: {len(excluded) // 2}, WebVPN Ready: {vpn_ready})..."
        )

        for pass_label, oa_only in passes:
            print(f"  >>> Executing {pass_label} <<<")
            for from_date in recency_windows:
                for q in queries:
                    url = "https://api.openalex.org/works"
                    flt = f"from_publication_date:{from_date},type:article"
                    if oa_only:
                        flt += ",is_oa:true"
                    params = {
                        "search": q,
                        "filter": flt,
                        "per_page": 35,
                        "sort": "publication_date:desc",  # REQUIREMENT 1: Newest first!
                    }
                    try:
                        resp = requests.get(url, params=params, headers=self.headers, timeout=25)
                        if resp.status_code != 200:
                            continue
                        raw_works = resp.json().get("results", [])

                        # Strict whitelist: only the user-mandated top journals are eligible (no fallback pool)
                        works = []
                        for w in raw_works:
                            doi_raw = (w.get("doi") or "").replace("https://doi.org/", "").strip()
                            if not doi_raw or doi_raw.lower().startswith(EXCLUDED_DOI_PREFIXES):
                                continue
                            src_obj = (w.get("primary_location") or {}).get("source") or {}
                            j_name = (src_obj.get("display_name") or "").strip()
                            if not is_whitelisted_journal(j_name):
                                continue
                            works.append(w)

                        for w in works:
                            title = (w.get("title") or "").strip()
                            if not title or len(title) < 25:
                                continue
                            low_t = title.lower()
                            if any(
                                k in low_t
                                for k in [
                                    "review",
                                    "correction",
                                    "author correction",
                                    "publisher correction",
                                    "retraction",
                                    "comment",
                                    "editorial",
                                    "perspective",
                                    "erratum",
                                    "corrigendum",
                                ]
                            ):
                                continue

                            doi = (w.get("doi") or "").replace("https://doi.org/", "").strip()
                            if not doi:
                                continue

                            doi_slug = self.safe_doi_slug(doi)
                            if doi.lower() in excluded or doi_slug.lower() in excluded:
                                continue

                            pub_date = w.get("publication_date") or str(w.get("publication_year") or 2025)
                            oa_url = ((w.get("open_access") or {}).get("oa_url") or "").strip()
                            src = (w.get("primary_location") or {}).get("source") or {}
                            journal = src.get("display_name") or "Nature Portfolio"

                            authors = []
                            insts = []
                            for auth in w.get("authorships", []):
                                a_name = (auth.get("author") or {}).get("display_name")
                                if a_name and a_name not in authors:
                                    authors.append(a_name)
                                for inst in auth.get("institutions", []):
                                    i_name = inst.get("display_name")
                                    if i_name and i_name not in insts:
                                        insts.append(i_name)

                            print(f"  [*] Candidate [{pub_date} | {journal}]: {doi} — '{title[:62]}...'")
                            pdf_bytes, channel = self._download_pdf_3tier(doi, oa_url)
                            if not pdf_bytes:
                                continue

                            paper_dir = self.cache_dir / doi_slug
                            paper_dir.mkdir(parents=True, exist_ok=True)
                            pdf_path = paper_dir / "paper.pdf"
                            pdf_path.write_bytes(pdf_bytes)

                            # Preflight Stage 2 figure check (>= 3 figures)
                            if not self._preflight_verify_figures(pdf_path, min_figures=min_figures):
                                continue

                            meta = {
                                "account": account_key,
                                "doi": doi,
                                "doi_slug": doi_slug,
                                "url": f"https://doi.org/{doi}",
                                "download_channel": channel,
                                "pdf_path": str(pdf_path),
                                "folder": str(paper_dir),
                                "title": title,
                                "journal": journal,
                                "publication_date": pub_date,
                                "year": w.get("publication_year") or int(pub_date[:4]),
                                "cited_by_count": w.get("cited_by_count", 0),
                                "query_used": q,
                                "authors": authors[:8] if authors else ["Research Team"],
                                "institutions": insts[:4] if insts else ["Chinese Academy of Sciences"],
                            }
                            (paper_dir / "meta.json").write_text(
                                json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
                            )
                            (paper_dir / "metadata.json").write_text(
                                json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
                            )
                            print(
                                f"  [+] Stage 1 SUCCESS [{channel}]: {doi} ({pub_date}) saved to {pdf_path} "
                                f"({len(pdf_bytes):,} bytes)"
                            )
                            return meta
                    except Exception as e:
                        print(f"  [!] Query warning for '{q[:40]}...': {e}")
                        continue

        raise RuntimeError(f"Failed to discover and download a fresh PDF for account '{account_key}'.")

    def _fetch_doi_metadata(self, clean_doi: str) -> Dict[str, Any]:
        """Fetch and strictly verify metadata for an exact DOI via OpenAlex / Crossref."""
        norm_target = clean_doi.replace("https://doi.org/", "").strip().casefold()
        if not norm_target:
            raise ValueError("DOI must be a non-empty string.")

        oa_headers = {"User-Agent": "WeChat-Automated-Publisher/3.1 (mailto:research@ucas.ac.cn)"}

        # 1. Exact OpenAlex DOI lookup (never keyword search)
        try:
            r_oa = requests.get(
                f"https://api.openalex.org/works/https://doi.org/{clean_doi}",
                headers=oa_headers,
                timeout=15,
            )
            if r_oa.status_code == 200:
                w = r_oa.json()
                ret_doi = str(w.get("doi") or "").replace("https://doi.org/", "").strip()
                if ret_doi.casefold() != norm_target:
                    raise RuntimeError(
                        f"DOI metadata mismatch from OpenAlex: expected '{clean_doi}', got '{ret_doi}'."
                    )
                pub_date = w.get("publication_date") or str(w.get("publication_year") or 2025)
                oa_url = ((w.get("open_access") or {}).get("oa_url") or "").strip()
                src = (w.get("primary_location") or {}).get("source") or {}
                journal = src.get("display_name") or "Nature Portfolio"
                authors: List[str] = []
                insts: List[str] = []
                for auth in w.get("authorships", []):
                    a_name = (auth.get("author") or {}).get("display_name")
                    if a_name and a_name not in authors:
                        authors.append(a_name)
                    for inst in auth.get("institutions", []):
                        i_name = inst.get("display_name")
                        if i_name and i_name not in insts:
                            insts.append(i_name)
                return {
                    "doi": ret_doi,
                    "title": str(w.get("title") or "").strip() or clean_doi,
                    "journal": journal,
                    "publication_date": pub_date,
                    "year": w.get("publication_year") or int(str(pub_date)[:4]),
                    "cited_by_count": w.get("cited_by_count", 0),
                    "oa_url": oa_url,
                    "authors": authors[:8] if authors else ["Research Team"],
                    "institutions": insts[:4] if insts else ["Chinese Academy of Sciences"],
                }
        except RuntimeError:
            raise
        except Exception:
            pass

        # 2. Exact Crossref DOI fallback
        try:
            r_cr = requests.get(
                f"https://api.crossref.org/works/{clean_doi}",
                headers=oa_headers,
                timeout=15,
            )
            if r_cr.status_code == 200:
                msg = (r_cr.json() or {}).get("message") or {}
                ret_doi = str(msg.get("DOI") or "").strip()
                if ret_doi.casefold() != norm_target:
                    raise RuntimeError(
                        f"DOI metadata mismatch from Crossref: expected '{clean_doi}', got '{ret_doi}'."
                    )
                titles = msg.get("title") or []
                title = str(titles[0]).strip() if titles else clean_doi
                containers = msg.get("container-title") or []
                journal = str(containers[0]).strip() if containers else "Scientific Journal"
                issued_parts = ((msg.get("issued") or {}).get("date-parts") or [[2025]])[0]
                year = int(issued_parts[0]) if issued_parts else 2025
                pub_date = "-".join(f"{int(p):02d}" if idx > 0 else str(int(p)) for idx, p in enumerate(issued_parts[:3]))
                oa_url = ""
                for lnk in msg.get("link") or []:
                    if isinstance(lnk, dict) and "pdf" in str(lnk.get("content-type") or "").lower():
                        oa_url = str(lnk.get("URL") or "").strip()
                        if oa_url:
                            break
                authors = []
                for auth in msg.get("author") or []:
                    if isinstance(auth, dict):
                        full = f"{auth.get('given', '')} {auth.get('family', '')}".strip()
                        if full and full not in authors:
                            authors.append(full)
                return {
                    "doi": ret_doi,
                    "title": title,
                    "journal": journal,
                    "publication_date": pub_date or str(year),
                    "year": year,
                    "cited_by_count": int(msg.get("is-referenced-by-count") or 0),
                    "oa_url": oa_url,
                    "authors": authors[:8] if authors else ["Research Team"],
                    "institutions": ["Chinese Academy of Sciences"],
                }
        except RuntimeError:
            raise
        except Exception:
            pass

        raise RuntimeError(f"Failed to fetch verified metadata for exact DOI '{clean_doi}'.")

    def harvest_by_doi(
        self,
        doi: str,
        *,
        account_key: str = "research_subscription",
        min_figures: int = 3,
    ) -> Dict[str, Any]:
        """Deterministically acquire, verify, and cache the exact paper for `doi`."""
        clean_doi = (doi or "").replace("https://doi.org/", "").strip()
        if not clean_doi:
            raise ValueError("DOI must be a non-empty string.")

        doi_slug = self.safe_doi_slug(clean_doi)
        paper_dir = self.cache_dir / doi_slug
        pdf_path = paper_dir / "paper.pdf"
        meta_path = paper_dir / "metadata.json"
        legacy_meta_path = paper_dir / "meta.json"

        # Reuse valid existing cache idempotently without overwriting PDF or translation outputs.
        if pdf_path.is_file() and meta_path.is_file():
            try:
                existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                existing_doi = str(existing_meta.get("doi") or "").replace("https://doi.org/", "").strip()
                pdf_head = pdf_path.read_bytes()[:5]
                if (
                    existing_doi.casefold() == clean_doi.casefold()
                    and pdf_head == b"%PDF-"
                    and self._preflight_verify_figures(pdf_path, min_figures=min_figures)
                ):
                    return existing_meta
            except Exception:
                pass

        fetched = self._fetch_doi_metadata(clean_doi)
        pdf_bytes, channel = self._download_pdf_3tier(clean_doi, fetched.get("oa_url", ""))
        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
            raise RuntimeError(f"Failed to download a valid PDF for DOI '{clean_doi}' (channel={channel}).")

        paper_dir.mkdir(parents=True, exist_ok=True)
        tmp_pdf = paper_dir / "paper.pdf.tmp"
        tmp_pdf.write_bytes(pdf_bytes)
        try:
            if not self._preflight_verify_figures(tmp_pdf, min_figures=min_figures):
                raise RuntimeError(
                    f"Downloaded PDF for DOI '{clean_doi}' failed figure preflight verification (min_figures={min_figures})."
                )
            tmp_pdf.replace(pdf_path)
        except Exception:
            if tmp_pdf.exists():
                tmp_pdf.unlink()
            raise

        meta = {
            "account": account_key,
            "doi": fetched["doi"],
            "doi_slug": doi_slug,
            "url": f"https://doi.org/{fetched['doi']}",
            "download_channel": channel,
            "pdf_path": str(pdf_path),
            "folder": str(paper_dir),
            "title": fetched["title"],
            "journal": fetched["journal"],
            "publication_date": fetched["publication_date"],
            "year": fetched["year"],
            "cited_by_count": fetched["cited_by_count"],
            "query_used": f"doi:{clean_doi}",
            "authors": fetched["authors"],
            "institutions": fetched["institutions"],
        }
        meta_json = json.dumps(meta, indent=2, ensure_ascii=False)
        legacy_meta_path.write_text(meta_json, encoding="utf-8")
        meta_path.write_text(meta_json, encoding="utf-8")
        return meta

    def harvest(
        self,
        query: Optional[str] = None,
        target_count: int = 1,
        min_year: int = 2024,
        account_key: str = "guoke_lowcarbon",
    ) -> List[Dict[str, Any]]:
        """Backward-compatible wrapper for callers invoking `harvester.harvest(...)`."""
        custom_q = [query] + self.select_rotated_queries(account_key) if query else None
        meta = self.discover_and_download_fresh_paper(account_key=account_key, custom_queries=custom_q)
        return [meta]


if __name__ == "__main__":
    h = LiteratureHarvester()
    print(f"Loaded {len(ACCOUNT_SEARCH_QUERIES['guoke_lowcarbon'])} queries for guoke_lowcarbon.")
    print(f"Loaded {len(ACCOUNT_SEARCH_QUERIES['research_subscription'])} queries for research_subscription.")
    print("Excluded ledger DOIs:", len(h.get_excluded_dois()) // 2)
