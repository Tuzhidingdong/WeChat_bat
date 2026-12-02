from __future__ import annotations
import argparse
from datetime import datetime
try:
    from .common import read_json,resolve_run_dir,write_json
except ImportError:
    from common import read_json,resolve_run_dir,write_json
def main()->int:
    p=argparse.ArgumentParser(description="Create an auditable Chinese article workspace for an agent/editor")
    p.add_argument("--run-dir",required=True);p.add_argument("--title",default="待编辑：AI 与科研前沿日报");a=p.parse_args()
    run=resolve_run_dir(a.run_dir);ranked=read_json(run/"ranked.json");selected=ranked.get("selected",[])
    if not selected:print("No selected items; nothing to compose.");return 2
    lines=["# "+a.title,"","> 摘要：请基于已核对来源撰写 1–2 句中文摘要。","","<!-- AGENT INSTRUCTIONS: Do not translate/reproduce full source articles. Synthesize verified facts, compare developments, mark uncertainty, and retain source references. -->","","## 今日值得关注的进展","","请先确定一条主线，再把相关报道组织成有逻辑的中文文章。不要按来源逐条机械翻译。","","## 重点事件"]
    for i,item in enumerate(selected,1):
        lines += [f"### {i}. {item['title']}","","（由编辑根据来源原文撰写中文概述与解读；不要把本占位段直接发布。）","",f"来源：[{item['source_name']}]({item['canonical_url']})","",f"来源摘要（仅供核验，不代表已核实全文）：{item.get('summary','')}",""]
    lines += ["## 观察与后续","","请写出有来源支持的趋势判断；区分事实与分析，不补造结论。","","## 来源与说明","","本文根据下列公开来源进行整理与中文解读。原始报道版权归原作者/出版方所有。",""]
    for item in selected:lines.append(f"- [{item['source_name']}：{item['title']}]({item['canonical_url']})")
    (run/"article.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    write_json(run/"metadata.json",{"title":a.title,"author":"","digest":"","cover_image":"","source_url":"","account":"","mode":""})
    notes={"generated_at":datetime.now().astimezone().isoformat(),"selected_record_ids":[x.get("record_id") for x in selected],
      "sources":[{"record_id":x.get("record_id"),"title":x["title"],"url":x["canonical_url"],"source_id":x["source_id"],"published_at":x.get("published_at"),"score":x.get("score")} for x in selected],"editor_review_required":True}
    write_json(run/"sources.json",notes)
    print(json.dumps({"article":str(run/"article.md"),"metadata":str(run/"metadata.json"),"source_count":len(selected),"state":"needs_editorial_composition"},ensure_ascii=False,indent=2));return 0
if __name__=="__main__":raise SystemExit(main())
