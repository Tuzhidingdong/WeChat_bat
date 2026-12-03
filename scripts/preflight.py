from __future__ import annotations
import argparse,html,json,re
from pathlib import Path
try:
    from .common import read_json,write_json
    from .collections import resolve_collection, load_native_profile_card, CollectionConfigError
except ImportError:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.common import read_json,write_json
    from scripts.collections import resolve_collection, load_native_profile_card, CollectionConfigError
def main()->int:
    p=argparse.ArgumentParser(description="Local WeChat article preflight; no network calls")
    p.add_argument("html_file");p.add_argument("--metadata");p.add_argument("--report");p.add_argument("--account");p.add_argument("--collections-config",default=str(Path(__file__).resolve().parents[1]/"config"/"collections.json"));a=p.parse_args()
    f=Path(a.html_file).resolve();raw=f.read_text(encoding="utf-8");meta=read_json(a.metadata or f.with_name("metadata.json"),default={})
    errors=[];warnings=[];title=meta.get("title","").strip();author=meta.get("author","");digest=meta.get("digest","")
    if not title:errors.append("WX010: title is empty in metadata.json")
    placeholders=("待编辑","请根据来源撰写","请先确定","（由编辑根据","仅供核验，不代表已核实全文","TODO","TBD")
    if any(marker in raw or marker in title for marker in placeholders):errors.append("WX900: article still contains template/agent placeholder text")
    account_key=(a.account or meta.get("account_key") or "").strip()
    configured_account=(meta.get("account_key") or "").strip()
    if a.account and configured_account and a.account != configured_account:
        errors.append("WX056: metadata.account_key does not match the account selected for this draft")
    pillar_id=(meta.get("pillar_id") or "").strip()
    if account_key:
        if not pillar_id:
            errors.append("WX052: metadata.json is missing pillar_id for account-specific collection footer")
        else:
            try:
                _,collection_account,collection=resolve_collection(account_key,pillar_id,a.collections_config)
                album_id=re.search(r"[?&]album_id=([^&#]+)",collection["url"])
                expected_album_href=html.escape(collection["url"],quote=True)
                if not album_id or album_id.group(1) not in raw or expected_album_href not in raw:
                    errors.append("WX050: rendered article is missing the exact selected account collection URL")
                if collection_account.get("biz_id") not in raw:
                    errors.append("WX053: collection footer does not match the selected Official Account")
                if raw.count("mp_profile_iframe_wrp") != 1:
                    errors.append("WX051: article must contain exactly one native WeChat Official Account profile card")
                else:
                    expected_card, _ = load_native_profile_card(account_key, a.collections_config)
                    if expected_card not in raw:
                        errors.append("WX057: native profile card does not match the selected Official Account")
            except (CollectionConfigError, OSError, ValueError) as exc:
                errors.append(f"WX054: collection configuration error: {exc}")
    elif pillar_id:
        errors.append("WX055: metadata.json has pillar_id but no account_key; two-account routing is ambiguous")
    formula_visible=re.sub(r"<pre\b[^>]*>.*?</pre>|<code\b[^>]*>.*?</code>"," ",raw,flags=re.I|re.S)
    if re.search(r"\\(?:frac|dfrac|tfrac|sqrt|Delta|gamma|alpha|beta|mathrm|operatorname)\b",formula_visible):errors.append("WX032: unrendered LaTeX command remains in visible article HTML")
    if len(title)>64:errors.append(f"WX011: title has {len(title)} chars (limit 64)")
    if len(author)>16:errors.append(f"WX012: author has {len(author)} chars (limit 16)")
    if len(digest)>120:errors.append(f"WX013: digest has {len(digest)} chars (limit 120)")
    if len(raw.encode("utf-8"))>1024*1024:errors.append("WX023: HTML body exceeds 1 MiB")
    if re.search(r'<\s*script\b|<\s*iframe\b|\son\w+\s*=',raw,re.I):errors.append("WX024: script, iframe or inline event handler found")
    if re.search(r'<img\b[^>]*\bsrc=["\']https?://(?![^"\']*mmbiz)',raw,re.I):errors.append("WX028: external image URL must be uploaded to WeChat CDN")
    for m in re.finditer(r'<img\b([^>]*)>',raw,re.I):
        attrs=m.group(1);local=re.search(r'data-local-path=["\']([^"\']+)',attrs);src=re.search(r'\bsrc=["\']([^"\']*)',attrs)
        if local:
            candidate=(f.parent/local.group(1)).resolve()
            if not candidate.is_file():errors.append(f"WX029: local image missing: {local.group(1)}")
            elif candidate.suffix.lower() not in {".jpg",".jpeg",".png"}:errors.append(f"WX030: body image must be jpg/png: {local.group(1)}")
            elif candidate.stat().st_size>1024*1024:errors.append(f"WX031: body image exceeds 1 MiB upload limit: {local.group(1)}")
        elif not src or not src.group(1):errors.append("WX106: image has neither src nor data-local-path")
    cover=meta.get("cover_image","")
    if not cover:warnings.append("WX040: no cover_image configured; news draft usually requires a permanent cover media_id")
    else:
        c=(f.parent/cover).resolve()
        if not c.is_file():errors.append(f"WX041: cover image missing: {cover}")
        elif c.stat().st_size>10*1024*1024:errors.append("WX043: cover image exceeds 10 MiB")
    if not meta.get("source_url") and not (f.parent/"sources.json").exists():warnings.append("WX202: source manifest missing")
    if not re.search(r"https?://",raw):warnings.append("WX205: article body has no visible source hyperlink")
    result={"file":str(f),"title":title,"bytes":len(raw.encode("utf-8")),"errors":errors,"warnings":warnings,"passed":not errors}
    report=Path(a.report).resolve() if a.report else f.with_name("preflight.json");write_json(report,result)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0 if not errors else 1
if __name__=="__main__":raise SystemExit(main())
