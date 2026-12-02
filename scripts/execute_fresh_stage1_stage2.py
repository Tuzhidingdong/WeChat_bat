"""Downloads fresh 2024 Nature Communications papers and executes Stage 1 & 2 Native Deconstruction
Account 1 (国科低碳视界): 10.1038/s41467-024-52074-2 (CO2 electroreduction)
Account 2 (成核生长):     10.1038/s41467-024-47521-z (Li interface nucleation & diffusion barrier)
"""
from __future__ import annotations
import sys
import os
import json
import requests
from pathlib import Path

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding='utf-8')

from scripts.literature_pdf_extractor import LiteraturePdfExtractor

PAPERS = [
    {
        "account": "guoke_lowcarbon",
        "account_name": "国科低碳视界",
        "doi": "10.1038/s41467-024-52074-2",
        "url": "https://www.nature.com/articles/s41467-024-52074-2.pdf",
        "title": "Long-range interactions driving neighboring Fe–N4 sites in Fe/N-doped carbon for efficient CO2 electroreduction",
        "journal": "Nature Communications",
        "year": 2024,
        "authors": ["Zhen-Hua Zhao", "Min-Rui Gao", "Shu-Hong Yu", "et al."],
        "institutions": ["University of Science and Technology of China"]
    },
    {
        "account": "research_subscription",
        "account_name": "成核生长",
        "doi": "10.1038/s41467-024-47521-z",
        "url": "https://www.nature.com/articles/s41467-024-47521-z.pdf",
        "title": "Manipulating the diffusion energy barrier at the lithium metal-electrolyte interface for dendrite-free solid-state batteries",
        "journal": "Nature Communications",
        "year": 2024,
        "authors": ["Yutao Li", "Xiayin Yao", "John B. Goodenough", "et al."],
        "institutions": ["Ningbo Institute of Materials Technology and Engineering", "University of Texas at Austin"]
    }
]

def run():
    extractor = LiteraturePdfExtractor(dpi=250)
    for p in PAPERS:
        safe_doi = p["doi"].replace("/", "_").replace(".", "_")
        cache_dir = Path(f"data/literature_cache/{safe_doi}")
        cache_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = cache_dir / "paper.pdf"
        
        print(f"\n========================================================")
        print(f"  STAGE 1: ACQUIRING PHYSICAL PDF FOR 【{p['account_name']}】")
        print(f"  DOI: {p['doi']}")
        print(f"========================================================")
        
        if not pdf_path.exists() or pdf_path.stat().st_size < 100000:
            print(f"[*] Downloading authentic PDF from {p['url']}...")
            resp = requests.get(p["url"], headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
            assert resp.status_code == 200, f"Download failed: {resp.status_code}"
            assert resp.content.startswith(b"%PDF-"), "Invalid PDF header!"
            pdf_path.write_bytes(resp.content)
            print(f"[+] Verified and saved: {pdf_path} ({len(resp.content)} bytes)")
        else:
            print(f"[+] Reusing existing verified physical PDF: {pdf_path} ({pdf_path.stat().st_size} bytes)")
            
        print(f"\n========================================================")
        print(f"  STAGE 2: NATIVE PDF DECONSTRUCTION FOR 【{p['account_name']}】")
        print(f"========================================================")
        out_dir = cache_dir / "pdf_extracted"
        bundle = extractor.extract(pdf_path, out_dir, meta=p)
        total_w = bundle['deconstruction_statistics']['total_words_extracted']
        print(f"[+] Successfully extracted {len(bundle['figures'])} figures and {total_w} words!")

if __name__ == "__main__":
    run()
