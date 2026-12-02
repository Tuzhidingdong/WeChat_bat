from __future__ import annotations
import argparse, json, math, re
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
try:
    from .common import ROOT, parse_datetime, read_json, resolve_run_dir, write_json
except ImportError:
    from common import ROOT, parse_datetime, read_json, resolve_run_dir, write_json

DEFAULT_PILLARS = [
 {"id":"scientific_agents","name":"科研智能体与 AI for Science","weight":1.0,"keywords":["AI for Science","scientific agent","research agent","科研智能体","科研 Agent","科研自动化"]},
 {"id":"computational_chemistry","name":"计算化学与原子尺度模拟","weight":1.0,"keywords":["computational chemistry","DFT","AIMD","CP2K","ORCA","第一性原理","计算化学","分子动力学"]},
 {"id":"multiscale_simulation","name":"多尺度模拟与材料计算","weight":0.95,"keywords":["multiscale simulation","materials simulation","多尺度模拟","材料计算","材料模拟"]},
 {"id":"scientific_ml","name":"科学机器学习与材料信息学","weight":1.0,"keywords":["MACE","DeepMD","graph neural network","GNN","机器学习势","科学机器学习","材料信息学"]},
 {"id":"research_data","name":"科研数据处理与证据链","weight":0.9,"keywords":["scientific data analysis","XRD","XANES","Raman","科研数据分析","实验数据","证据链"]},
 {"id":"literature_manuscript","name":"文献研究与论文工作流","weight":0.85,"keywords":["literature review","scientific writing","manuscript","文献研究","论文写作","科研知识管理"]},
 {"id":"industrial_rd","name":"产业研发与技术转化","weight":0.75,"keywords":["industrial R&D","battery","catalysis","energy materials","产业研发","技术转化","电池","催化"]}
]
AUDIENCE_TERMS = ["research","researcher","scientist","laboratory","materials","chemistry","battery","catalysis","energy","simulation","molecular","experiment","paper","科研","研究","实验","材料","化学","电池","催化","能源","模拟","计算"]

def matches(text: str, keywords: list[str]) -> list[str]:
    lower = text.casefold()
    return [word for word in keywords if word.casefold() in lower]

def evaluate_relevance(item: dict, strategy: dict) -> dict:
    text = " ".join(str(item.get(k, "")) for k in ("title","summary","content")).casefold()
    pillars = strategy.get("content_pillars") or DEFAULT_PILLARS
    found = []
    for pillar in pillars:
        terms = matches(text, pillar.get("keywords", []))
        if terms:
            found.append({"id":pillar["id"],"name":pillar["name"],"weight":float(pillar.get("weight",1.0)),"matched_terms":terms[:10]})
    weighted = sum(p["weight"] * min(1.0,len(p["matched_terms"])/2.0) for p in found)
    denom = max(1.0,sum(float(p.get("weight",1.0)) for p in pillars))
    relevance = min(1.0,weighted/min(3.0,denom))
    audience = matches(text,AUDIENCE_TERMS)
    return {"website_relevance":round(relevance,4),"audience_fit":round(min(1.0,len(set(audience))/4.0),4),
            "matched_pillars":found,"matched_audience_terms":audience[:12]}

def score(item: dict, now: datetime, strategy: dict | None = None, weights: dict | None = None) -> tuple[float,dict]:
    strategy = strategy or {}
    dt = parse_datetime(item.get("published_at"))
    age = max(0.0,(now-dt).total_seconds()/3600) if dt else 72.0
    components = {"freshness":math.exp(-age/48.0) if dt else 0.15,
                  "source_trust":max(0.0,min(1.0,float(item.get("source_trust",0.6)))),
                  "summary_depth":min(1.0,len(item.get("summary",""))/900.0)}
    relevance = evaluate_relevance(item,strategy)
    components.update({"website_relevance":relevance["website_relevance"],"audience_fit":relevance["audience_fit"]})
    weights = weights or {"freshness":0.16,"source_trust":0.20,"website_relevance":0.42,"audience_fit":0.14,"summary_depth":0.08}
    total = sum(max(0.0,float(v)) for v in weights.values()) or 1.0
    value = sum(components[k]*max(0.0,float(weights.get(k,0.0))) for k in components)/total
    parts = {k:round(v,3) for k,v in components.items()}
    parts.update(relevance)
    return round(value,4),parts

def build_cta_url(cta: dict, article_id: str) -> str:
    parts = urlsplit(cta.get("url","https://www.aequoai.com/"))
    params = dict(parse_qsl(parts.query))
    params.update({"utm_source":cta.get("utm_source","wechat"),"utm_medium":cta.get("utm_medium","organic"),
                   "utm_campaign":cta.get("utm_campaign","aequo_science_insights"),
                   "utm_content":re.sub(r"[^a-zA-Z0-9_-]+","-",article_id).strip("-")[:60] or "article"})
    return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(params),parts.fragment))

def main() -> int:
    p=argparse.ArgumentParser(description="Rank stories by Aequo audience and website relevance")
    p.add_argument("--run-dir",required=True);p.add_argument("--editorial-config",default=str(ROOT/"config/editorial.json"));a=p.parse_args()
    run=resolve_run_dir(a.run_dir);cfg=read_json(a.editorial_config,default={});strategy=cfg.get("growth_strategy",{})
    data=read_json(run/"deduplicated.json");now=datetime.now(timezone.utc);ranked=[];rejected=[]
    for item in data.get("records",[]):
        value,parts=score(item,now,strategy,strategy.get("scoring_weights",{}));item["score"]=value;item["score_breakdown"]=parts
        if parts["website_relevance"] < float(strategy.get("minimum_website_relevance",0.0)):
            item["editorial_rejection_reason"]="below_minimum_website_relevance";rejected.append(item);continue
        if value >= float(cfg.get("min_score",0.0)):ranked.append(item)
        else:item["editorial_rejection_reason"]="below_minimum_total_score";rejected.append(item)
    ranked.sort(key=lambda x:(x["score"],x.get("published_at") or ""),reverse=True)
    ranked=ranked[:int(cfg.get("max_candidates",120))];selected=ranked[:int(cfg.get("top_n",10))]
    cta=strategy.get("cta",{})
    for item in selected:
        item["content_pillar_ids"]=[p["id"] for p in item["score_breakdown"]["matched_pillars"]]
        item["suggested_cta_url"]=build_cta_url(cta,item.get("title",item.get("canonical_url","article")))
    write_json(run/"ranked.json",{"ranked":ranked,"selected":selected,"rejected":rejected,"count":len(ranked),"rejected_count":len(rejected),
                                  "strategy":{"primary_goal":strategy.get("primary_goal","editorial_quality"),"website":strategy.get("website")}})
    lines=["# Aequo 导向选题简报","",f"- 生成时间（UTC）：{now.isoformat()}",f"- 合格候选：{len(ranked)}；拒绝：{len(rejected)}；建议选题：{len(selected)}",
           "- 核心目标：吸引科研与产业研发目标读者访问 Aequo 官网，而非追求泛 AI 流量。","","## 选题排序"]
    for i,item in enumerate(selected,1):
        b=item["score_breakdown"];pillars=", ".join(p["name"] for p in b["matched_pillars"]) or "未分类"
        lines += [f"### {i}. {item['title']}",f"- 综合分：{item['score']}；官网相关度：{b['website_relevance']}；目标读者匹配：{b['audience_fit']}",
                  f"- 内容支柱：{pillars}",f"- 来源：{item['source_name']}（可信度 {item['source_trust']}）",
                  f"- 发布时间：{item.get('published_at') or '未知'}",f"- 链接：{item['canonical_url']}",f"- 摘要：{item.get('summary','')[:800]}",
                  f"- 评分解释：{json.dumps(b,ensure_ascii=False)}",f"- 建议官网 CTA：{item.get('suggested_cta_url',strategy.get('website','https://www.aequoai.com/'))}",
                  "- 编辑任务：核对原始来源，解释对科研/研发工作流的实际意义；不得虚构 Aequo 已有案例或能力。",""]
    if not selected:lines += ["本轮没有达到相关性门槛的选题。不要降低门槛来凑数。",""]
    (run/"editorial_brief.md").write_text("\n".join(lines),encoding="utf-8")
    print(json.dumps({"ranked":len(ranked),"rejected":len(rejected),"selected":len(selected),"brief":str(run/"editorial_brief.md")},ensure_ascii=False,indent=2))
    return 0
if __name__=="__main__":raise SystemExit(main())
