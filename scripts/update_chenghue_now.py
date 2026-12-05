import sys, os
sys.path.insert(0, os.path.abspath("."))
from pathlib import Path
import json

from scripts.build_and_ingest_today_drafts import (
    render,
    count_chinese,
    CHENGHUE_SLOT1_MD,
    CHENGHUE_SLOT2_MD,
    CHENGHUE_SLOT3_MD,
    CHENGHUE_SLOT4_MD,
    CHENGHUE_COVER_INFO
)
from scripts.multi_draft_builder import build_multi_article_draft

print("CHENGHUE_COVER_INFO:", CHENGHUE_COVER_INFO)

c_art1_html = render(CHENGHUE_SLOT1_MD, metadata={"account_key": "research_subscription", "pillar_id": "literature_manuscript"})
c_art2_html = render(CHENGHUE_SLOT2_MD, metadata={"account_key": "research_subscription", "pillar_id": "scientific_agents"})
c_art3_html = render(CHENGHUE_SLOT3_MD, metadata={"account_key": "research_subscription", "pillar_id": "research_data"})
c_art4_html = render(CHENGHUE_SLOT4_MD, metadata={"account_key": "research_subscription", "pillar_id": "computational_chemistry"})

chenghue_articles = [
    {
        "title": "Nat. Commun. 顶刊精读 ｜ 纯液态金属固-液界面晶体生长与非热激活成核动力学碰撞模型",
        "author": "成核生长",
        "digest": "超大规模分子动力学与机器学习序参量重构揭示纯金属固-液相界两步耦合机制，提出全新联合扩散/碰撞晶体生长解析动力学方程，终结经典百年理论争议。",
        "pillar_id": "literature_manuscript",
        "html_body": c_art1_html,
        "file_id": CHENGHUE_COVER_INFO["file_id"],
        "cdn_url": CHENGHUE_COVER_INFO["cdn_url"],
        "cover_name": CHENGHUE_COVER_INFO["cover_name"]
    },
    {
        "title": "显微学前沿 ｜ 原位冷冻球差校正扫描透射电镜（Cryo-STEM）实景捕捉非平衡态固液相界原子级预成核簇演化动态",
        "author": "成核生长",
        "digest": "超快毫秒深冷玻璃化制样与低剂量直接电子探测技术首次在真实原子尺度实景记录无序预成核团簇向晶核突变的二级相变全过程。",
        "pillar_id": "scientific_agents",
        "html_body": c_art2_html
    },
    {
        "title": "基金指南 ｜ 2026 年度国家自然科学基金工程与材料科学部“金属结晶凝固与微观组织调控”核心评审导向解析",
        "author": "成核生长",
        "digest": "深度解析国家自然科学基金 E 科学部关于深过冷非平衡结晶、增材制造微熔池非平衡凝固及跨尺度物理相场建模的资助战略与函评要点。",
        "pillar_id": "research_data",
        "html_body": c_art3_html
    },
    {
        "title": "模拟实操 ｜ LAMMPS 分子动力学模拟液态金属凝固形核过程：Voronoi 多面体拓扑结构与结晶序参量计算指南",
        "author": "成核生长",
        "digest": "手把手实战演示利用 LAMMPS 搭建纯金属深过冷等温结晶体系，结合 Voronoi 多面体拓扑指数与 Ovito 序参量定量提取相变转移动力学。",
        "pillar_id": "computational_chemistry",
        "html_body": c_art4_html
    }
]

res = build_multi_article_draft("research_subscription", chenghue_articles, update_appmsgid="100000276")
print("RESULT:", res)
