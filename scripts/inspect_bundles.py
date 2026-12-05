import json
from pathlib import Path

def inspect_paper(cache_name):
    p = Path(f"data/literature_cache/{cache_name}/pdf_extracted/full_paper_bundle.json")
    d = json.loads(p.read_text(encoding="utf-8"))
    out = []
    out.append(f"Cache: {cache_name}")
    out.append(f"Title: {d.get('meta', {}).get('title', '')}")
    out.append(f"Abstract: {d.get('abstract', '')}")
    out.append(f"Total Figures: {len(d.get('figures', []))}")
    for f in d.get("figures", []):
        out.append(f"\n[Figure {f.get('label')}] (Page {f.get('page_number')})")
        out.append(f"Subpanels: {f.get('subpanels_detected')}")
        out.append(f"Local Path: {f.get('local_path')}")
        out.append(f"Full Caption:\n{f.get('full_caption')}")
    out_file = Path(f"data/literature_cache/{cache_name}/pdf_extracted/summary_inspection.txt")
    out_file.write_text("\n".join(out), encoding="utf-8")
    print(f"Written to {out_file}")

inspect_paper("10_1038_s41467-024-52074-2")
inspect_paper("10_1038_s41467-024-47521-z")
