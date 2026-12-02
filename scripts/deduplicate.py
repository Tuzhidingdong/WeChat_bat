from __future__ import annotations
import argparse,json
from collections import defaultdict
try:
    from .common import read_json,resolve_run_dir,normalize_title,normalize_url,write_json
except ImportError:
    from common import read_json,resolve_run_dir,normalize_title,normalize_url,write_json
def main()->int:
    p=argparse.ArgumentParser(description="Deduplicate collected news items");p.add_argument("--run-dir",required=True);p.add_argument("--input",default="collected.json");a=p.parse_args()
    run=resolve_run_dir(a.run_dir);data=read_json(run/a.input);seen_urls=set();title_buckets=defaultdict(list);unique=[];duplicates=[]
    for item in data.get("records",[]):
        url=normalize_url(item.get("url",""));title=normalize_title(item.get("title",""))
        if not url or not title:continue
        if url in seen_urls:duplicates.append({"record_id":item.get("record_id"),"duplicate_of_url":url,"reason":"same_url"});continue
        if title_buckets[title]:duplicates.append({"record_id":item.get("record_id"),"duplicate_of":title_buckets[title][0].get("record_id"),"reason":"same_normalized_title"});continue
        item["canonical_url"]=url;seen_urls.add(url);title_buckets[title].append(item);unique.append(item)
    write_json(run/"deduplicated.json",{"records":unique,"duplicates":duplicates,"input_count":len(data.get("records",[])),"unique_count":len(unique)})
    print(json.dumps({"input":len(data.get("records",[])),"unique":len(unique),"duplicates":len(duplicates)},ensure_ascii=False,indent=2));return 0
if __name__=="__main__":raise SystemExit(main())
