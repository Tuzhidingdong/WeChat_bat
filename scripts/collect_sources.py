from __future__ import annotations
import argparse,json,time,urllib.error,urllib.request,xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import datetime,timedelta,timezone
from pathlib import Path
from typing import Any
try:
    from .common import ROOT,html_to_text,parse_datetime,read_json,resolve_run_dir,sha256_text,write_json
except ImportError:
    from common import ROOT,html_to_text,parse_datetime,read_json,resolve_run_dir,sha256_text,write_json
def _first_text(node:ET.Element,names:tuple[str,...])->str:
    for name in names:
        found=node.find(name)
        if found is not None:
            value="".join(found.itertext()).strip()
            if value:return value
        for child in node.iter():
            if child.tag.split("}")[-1]==name:
                value="".join(child.itertext()).strip()
                if value:return value
    return ""
def _feed_items(payload:bytes,source:dict[str,Any])->list[dict[str,Any]]:
    try:root=ET.fromstring(payload)
    except ET.ParseError as exc:raise ValueError(f"Invalid XML feed: {exc}") from exc
    nodes=[n for n in root.iter() if n.tag.split("}")[-1] in {"item","entry"}];items=[]
    for node in nodes:
        title=_first_text(node,("title",));link=""
        for child in node:
            if child.tag.split("}")[-1]=="link":
                link=child.attrib.get("href") or (child.text or "").strip()
                if link:break
        if not link:link=_first_text(node,("guid","id"))
        summary=_first_text(node,("summary","description","encoded","content"))
        published=_first_text(node,("published","updated","pubDate","date","issued"))
        author=_first_text(node,("name","author"));dt=parse_datetime(published)
        if title and link:
            items.append({"title":html_to_text(title),"url":link,"summary":html_to_text(summary),"published_at":dt.isoformat() if dt else None,
              "author":author,"source_id":source["id"],"source_name":source.get("name",source["id"]),
              "category":source.get("category","other"),"source_trust":float(source.get("trust",0.7)),"source_type":source.get("type","rss")})
    return items
def _json_feed(payload:bytes,source:dict[str,Any])->list[dict[str,Any]]:
    data=json.loads(payload.decode("utf-8-sig"));items=[]
    for entry in data.get("items",[]):
        title=entry.get("title") or "";url=entry.get("url") or entry.get("external_url") or ""
        content=entry.get("content_text") or entry.get("summary") or entry.get("content_html") or ""
        dt=parse_datetime(entry.get("date_published") or entry.get("date_modified"))
        if title and url:
            items.append({"title":html_to_text(title),"url":url,"summary":html_to_text(content),"published_at":dt.isoformat() if dt else None,
              "author":", ".join(a.get("name","") for a in entry.get("authors",[])),"source_id":source["id"],
              "source_name":source.get("name",source["id"]),"category":source.get("category","other"),
              "source_trust":float(source.get("trust",0.7)),"source_type":"json"})
    return items
def collect_one(source:dict[str,Any],timeout:int,user_agent:str,max_items:int)->tuple[list[dict[str,Any]],dict[str,Any]]:
    started=time.monotonic();req=urllib.request.Request(source["url"],headers={"User-Agent":user_agent,"Accept":"application/atom+xml, application/rss+xml, application/feed+json, application/json, */*"})
    try:
        with urllib.request.urlopen(req,timeout=timeout) as response:
            raw=response.read(8*1024*1024+1)
        if len(raw)>8*1024*1024:raise ValueError("Feed exceeds 8 MiB safety limit")
        records=_json_feed(raw,source) if source.get("type")=="json" else _feed_items(raw,source)
        records=records[:max_items]
        return records,{"source_id":source["id"],"status":"ok","items":len(records),"elapsed_ms":round((time.monotonic()-started)*1000),"error":None}
    except (urllib.error.URLError,TimeoutError,OSError,ValueError,ET.ParseError,json.JSONDecodeError) as exc:
        return [],{"source_id":source.get("id","unknown"),"status":"error","items":0,"elapsed_ms":round((time.monotonic()-started)*1000),"error":str(exc)[:400]}
def main()->int:
    p=argparse.ArgumentParser(description="Collect RSS / Atom / JSON Feed items")
    p.add_argument("--config",default=str(ROOT/"config/sources.json"));p.add_argument("--output",help="Output run directory");p.add_argument("--max-workers",type=int,default=2);a=p.parse_args()
    config=read_json(a.config);run_dir=resolve_run_dir(a.output);run_dir.mkdir(parents=True,exist_ok=True)
    sources=[s for s in config.get("sources",[]) if s.get("enabled",True)];records=[];health=[]
    with ThreadPoolExecutor(max_workers=max(1,min(a.max_workers,3))) as pool:
        futures={pool.submit(collect_one,s,int(config.get("request_timeout_seconds",20)),config.get("user_agent","WeChat-control/0.1"),int(config.get("max_items_per_source",40))):s for s in sources}
        for future in as_completed(futures):
            items,status=future.result();records.extend(items);health.append(status)
    now=datetime.now(timezone.utc);lookback=timedelta(hours=float(config.get("lookback_hours",24)));fresh=[]
    for record in records:
        dt=parse_datetime(record.get("published_at"))
        if dt and now-lookback<=dt<=now+timedelta(hours=2):fresh.append(record)
        elif dt is None:record["date_status"]="unknown";fresh.append(record)
    for item in fresh:item["record_id"]=sha256_text(item["url"]+"\n"+item["title"])[:16];item["fetched_at"]=now.isoformat()
    write_json(run_dir/"collected.json",{"generated_at":now.isoformat(),"lookback_hours":config.get("lookback_hours",24),"records":fresh})
    write_json(run_dir/"source_health.json",{"generated_at":now.isoformat(),"sources":sorted(health,key=lambda x:x["source_id"]),"total_records":len(records),"fresh_records":len(fresh)})
    print(json.dumps({"run_dir":str(run_dir),"sources":len(sources),"fresh_records":len(fresh),"source_errors":sum(x["status"]!="ok" for x in health)},ensure_ascii=False,indent=2))
    return 0 if fresh else 2
if __name__=="__main__":raise SystemExit(main())
