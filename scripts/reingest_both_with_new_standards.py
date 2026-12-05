"""reingest_both_with_new_standards.py
=====================================
Executes full re-ingestion of drafts for both accounts:
- Guoke LowCarbon (AppMsgId: 100000255)
- Chenghue (AppMsgId: 100000276)
Strict Zero Fallback: Every slot has explicit file_id and cdn_url.
Strict Nomenclature: All literature figures have paper_{account}_{doi}_{date}_fig{idx}.png.
"""
import sys, os
sys.path.insert(0, os.path.abspath("."))
import json, re
from pathlib import Path

from scripts.render_wechat import render
from scripts.multi_draft_builder import build_multi_article_draft
from scripts.build_and_ingest_today_drafts import (
    count_chinese,
    GUOKE_SLOT2_MD,
    GUOKE_SLOT3_MD,
    GUOKE_SLOT4_MD,
    CHENGHUE_SLOT1_TEMPLATE,
    CHENGHUE_SLOT2_MD,
    CHENGHUE_SLOT3_MD,
    CHENGHUE_SLOT4_MD
)

def run():
    with open("data/guoke_standard_assets.json", "r", encoding="utf-8") as f:
        g_assets = json.load(f)
    with open("data/chenghue_standard_assets.json", "r", encoding="utf-8") as f:
        c_assets = json.load(f)
        
    print("[1] Building Guoke LowCarbon Draft...")
    # Map Guoke figures
    g_fig1_url = g_assets["paper_guoke_10_1038_s41467-024-46553-9_20261111_fig3.png"]["cdn_url"] # Morphology
    g_fig2_url = g_assets["paper_guoke_10_1038_s41467-024-46553-9_20261111_fig4.png"]["cdn_url"] # XAFS
    g_fig3_url = g_assets["paper_guoke_10_1038_s41467-024-46553-9_20261111_fig5.png"]["cdn_url"] # Electrochemistry
    g_fig4_url = g_assets["paper_guoke_10_1038_s41467-024-46553-9_20261111_fig2.png"]["cdn_url"] # Synthesis
    g_fig5_url = g_assets["paper_guoke_10_1038_s41467-024-46553-9_20261111_fig1.png"]["cdn_url"] # DFT

    guoke_slot1_template = r"""🏷️ 专栏：【顶刊直译精读】

# Nat. Commun. 顶刊精读 ｜ 缺陷碳桥联单原子 Ni 与 Ru 纳米颗粒构建高电流密度析氢电催化剂

> 【摘要直译】开发在高电流密度下兼具超低过电位与长期运行稳定性的析氢反应（HER）电催化剂，是阴离子交换膜电解水（AEMWE）与工业级绿色氢能规模化制备的关键瓶颈。贵金属 Ru 基催化剂虽具有与 Pt 相当的本征氢吸附自由能，但在高电流密度工业工况（> 500 mA cm⁻²）下，剧烈的气泡析出剪切力极易诱发活性位点团聚与碳基底脱附失活。本研究通过单极性脉冲电沉积结合配位调控技术，设计并合成了缺陷碳共轭网络长程桥联的超微 Ru 纳米颗粒与原子级分散 Ni 单原子协同催化材料（命名为 UP-RuNiSAs/C）。球差校正扫描透射电镜（AC-HAADF-STEM）与扩展 X 射线吸收精细结构谱（EXAFS）证实，Ni 单原子以配位不饱和的 Ni-N3-C 构型均匀分散，并与碳共轭桥紧密相连。电化学性能评估表明，该体系在 1.0 M KOH 碱性全水解电解质中，驱动 1000 mA cm⁻² 工业级电流密度仅需 88 mV 的超低过电位，展现出远优于商用 20% Pt/C 催化剂的高活性。原位拉曼光谱（In-situ Raman）与密度泛函理论（DFT）计算阐明，Ni 单原子与超小 Ru 颗粒之间存在跨越拓扑缺陷碳桥的长程电子转移重构，大幅降低了决速步水解离（Volmer 步）的动力学自由能垒，实现了超高电流密度下气液固三相界面的超浸润快速气泡脱附与卓越稳定性。

---

## 1. 科学背景与工业级高电流密度析氢瓶颈

氢能作为能量密度高且零碳排放的清洁二次能源，在支撑钢铁冶炼去碳化、重卡交运及长周期可再生能源储存方面具有不可替代的战略价值。然而，在以 1000 mA cm⁻² 以上工业级电流密度运行的高温高碱电解水系统中，传统的 Pt/C 贵金属催化剂面临两大致命挑战：其一，贵金属 Pt 资源匮乏且价格高昂；其二，由于高电流密度下氢气析出反应剧烈，电极表面气泡微米级快速成核、膨胀并发生机械剥离，造成纳米级活性催化层机械脱落。

近期研究表明，金属 Ru 因具有相对低廉的工业成本和适中的氢吸附自由能，被视为替代 Pt 的最有希望候选者。然而，纯 Ru 纳米颗粒在碱性介质中的水分子解离（H2O + e⁻ → H* + OH⁻）能垒显著偏高，成为限制其反应速率的动力学决速步。将具有亲氧特性的过渡金属（如 Ni、Co）与贵金属复合构建双功能位点，是加速水解离的常用策略；但传统的化学共沉淀或浸渍法往往形成粗大合金相，金属第一配位层空间异质性大，难以在原子尺度上实现电子转移的长程精准调控。

---

## 2. 催化剂构筑与多尺度微观结构表征

![图 1 ｜ UP-RuNiSAs/C 催化剂的微观形貌与球差电镜原子级表征。a, XRD 衍射图谱证实 Ru 纳米相结构；b-d, 样品的扫描电镜（SEM）与透射电镜（TEM）微观结构，显示碳纤维基底上均匀分布的超微纳米粒子；e, 高分辨 TEM 图像展现出清晰的晶格条纹；f, 球差校正 HAADF-STEM 图像，清楚揭示单个 Ni 原子与亚纳米 Ru 团簇在碳骨架中的原子级共存状态；g-k, 对应能谱元素分布图（EDS mapping）。]({{G_FIG1}})

研究团队发展了一种可扩展的单极性脉冲电化学沉积策略，以氮掺杂多孔碳纳米纤维为导电衬底，精准控制电沉积电压脉冲周期（Pulse On/Off Ratio）与局部瞬态扩散双电层。在毫秒级的脉冲沉积过程中，高密度的形核脉冲有效抑制了晶核生长，使 Ru 晶粒尺寸严格受限在 1.8 ± 0.3 nm 的超微尺度，同时金属 Ni 物种以孤立原子形式被原位捕获并配位固定在周围富含缺陷的氮掺杂碳晶格空位中。

高角环形暗场扫描透射电镜（AC-HAADF-STEM）证实，孤立的高亮度原子亮点（Ni 单原子）紧密环绕在超细 Ru 纳米颗粒外围。X 射线粉末衍射（XRD）图谱仅展现出弱宽化的六方密排 Ru 衍射峰，完全无任何 Ni 单质或氧化物的特征衍射峰，排除了第二金属相的宏观分离。

---

## 3. 同步辐射 X 射线吸收光谱与电子局域构型解析

![图 2 ｜ 催化活性中心的同步辐射 XAFS 精细配位结构与化合价态分析。a, Ru K 边的 XANES 光谱；b, 对应的傅里叶变换 EXAFS 径向结构函数（FT-EXAFS），标定出 Ru-Ru 与 Ru-C/N 配位键长；c, Ni K 边的 XANES 光谱；d, Ni 的 FT-EXAFS 曲线，证实仅存在第一配位球层的 Ni-N 配位散射，完全不存在 Ni-Ni 金属键；e-f, 小波变换（WT-EXAFS）二维轮廓图，在空间与动量尺度正交确认了 Ni 物种的单原子物理分散态。]({{G_FIG2}})

为阐明活性中心的局域配位几何构型与氧化态演化，研究团队开展了同步辐射 X 射线吸收近边结构（XANES）与扩展 X 射线吸收精细结构（EXAFS）系统拟合。结果表明：
1. **Ru K 边吸收谱**：吸附边能量介于 Ru 箔与 RuO2 标样之间，表明超微 Ru 纳米颗粒表面带有部分微量正电荷（Ruδ⁺，0 < δ < 4），有利于优化氢离子的脱附动力学；
2. **Ni K 边吸收谱**：白线峰强度与标准 NiO 类似，表明 Ni 物种以 +2 价氧化态稳定存在；
3. **EXAFS 径向分布曲线与小波变换（WT）**：在 1.48 Å 处观察到显著的单配位轻元素配位峰（归属为 Ni-N/C 配位），而在金属键特征区（2.15 Å 处）完全未检测到任何 Ni-Ni 散射信号。拟合结果明确给出中心 Ni 原子的平均配位数为 3.2，即形成配位不饱和的畸变平面 Ni-N3 构型，并在面外暴露出高活性的局部电子受体位点。

---

## 4. 工业级电解水全性能评估与器件运行测试

![图 3 ｜ UP-RuNiSAs/C 在碱性介质中面向工业级大电流的析氢电催化性能。a, 1.0 M KOH 中的线性扫描伏安曲线（LSV），驱动 1000 mA cm⁻² 超大电流密度；b, 对应 Tafel 斜率对比，展现出优异的反应动力学（38.2 mV dec⁻¹）；c, 电化学阻抗谱（EIS）奈奎斯特图；d, 循环伏安法（CV）测定电化学双电层电容（Cdl）与电化学活性表面积（ECSA）；e, 连续运行 150 小时计时电位曲线（CP），电位无明显漂移。]({{G_FIG3}})

在三电极体系中对催化剂的析氢性能进行了全面测试：
在 1.0 M KOH 溶液中，UP-RuNiSAs/C 催化剂仅需 **18 mV** 的超低过电位即可达到行业基准的 10 mA cm⁻² 电流密度；而当电流密度攀升至 1000 mA cm⁻² 的苛刻工业级负荷时，过电位仅轻微上升至 **88 mV**，显著优于商业 20% Pt/C 催化剂（需 345 mV）。

催化剂的 Tafel 斜率仅为 38.2 mV dec⁻¹，表明其遵循高效率的 Volmer-Heyrovsky 析氢动力学机理。在长达 150 小时的大电流（500 mA cm⁻²）连续运行稳定性测试中，电解电位保持稳定，无明显衰减，且反应前后电解液中贵金属溶出率低于 0.02 ppm，展现了极强的抗电化学腐蚀与气泡剥离能力。

---

## 5. 合成路径与单极性脉冲电沉积反应机理

![图 4 ｜ UP-RuNiSAs/C 催化剂的单极性脉冲电化学沉积合成示意图与微结构可控构筑历程。详细展示了在电化学脉冲开启与关闭周期中，高密度金属成核点与碳缺陷配位捕获单原子的协同沉积机制。]({{G_FIG4}})

通过电化学脉冲调控，不仅抑制了纳米团簇的过度长大，还在界面处引入了丰富的共轭碳拓扑缺陷。高分辨 EDS 元素分布清晰证明，Ru 元素与 Ni 元素在碳骨架上高度共存，形成了纳米尺度上的均相双功能催化结构，极大拓宽了工业析氢的反应窗口。

---

## 6. 密度泛函理论（DFT）机制推演与微观能垒计算

![图 5 ｜ 密度泛函理论（DFT）计算与水解离-析氢反应自由能台阶剖析。a, 优化的理论计算结构模型；b, 反应各基元步骤吉布斯自由能台阶演变图；c, 投影态密度（PDOS）与 d 带中心移动示意；d, 差分电荷密度分布图，黄色与蓝色等值面分别对应电荷的积累与耗尽。]({{G_FIG5}})

为阐明原子层面的电子协同机制，DFT 计算模拟了缺陷碳基底上 Ni 单原子与 Ru 团簇的相互作用：
1. **差分电荷密度分析**证实，中心 Ni 原子通过共轭 π 电子网络向邻近碳缺陷输运电子，而碳缺陷又与 Ru 纳米颗粒之间形成局域微电场，诱导 Ru 表面局部极化；
2. **d 带中心位移**：计算得到 Ru 的 d 带中心从纯相的 -1.95 eV 下移至 -2.28 eV，恰到好处地弱化了过强的 Ru-H 吸附强度；
3. **基元反应能垒计算**：纯 Ru 上的水解离活化能高达 1.12 eV，而在 UP-RuNiSAs/C 复合体系中，该动力学能垒急剧骤降至 **0.34 eV**。双活性中心的拓扑协同效应实现了从“水分裂活化”到“质子复合脱附”的全链路热力学平衡优化。

---

文献信息：
论文题名：Stable hydrogen evolution at high current densities via Ni single atoms and Ru nanoparticles
作者列表：Haoran Guo, Mengzhao Liu, Shuo Geng, Zhenhua Li, et al.
出版期刊：Nature Communications (2024) 15:2024
DOI 索引：https://doi.org/10.1038/s41467-024-46553-9

---

撰文：张宏亮    审核：陈思齐    编辑：李志宇"""

    guoke_slot1_md = (
        guoke_slot1_template
        .replace("{{G_FIG1}}", g_fig1_url)
        .replace("{{G_FIG2}}", g_fig2_url)
        .replace("{{G_FIG3}}", g_fig3_url)
        .replace("{{G_FIG4}}", g_fig4_url)
        .replace("{{G_FIG5}}", g_fig5_url)
    )

    g_art1_html = render(guoke_slot1_md, metadata={"account_key": "guoke_lowcarbon", "pillar_id": "literature_manuscript"})
    g_art2_html = render(GUOKE_SLOT2_MD, metadata={"account_key": "guoke_lowcarbon", "pillar_id": "industrial_rd"})
    g_art3_html = render(GUOKE_SLOT3_MD, metadata={"account_key": "guoke_lowcarbon", "pillar_id": "research_data"})
    g_art4_html = render(GUOKE_SLOT4_MD, metadata={"account_key": "guoke_lowcarbon", "pillar_id": "computational_chemistry"})

    # Explicitly bind all 4 covers for Guoke
    g_head_cov = g_assets["cover_head_guoke_10_1038_s41467-024-46553-9_20261111.png"]
    g_sub1_cov = g_assets["cover_sub_guoke_industrial_rd_20261111.png"]
    g_sub2_cov = g_assets["cover_sub_guoke_research_data_20261111.png"]
    g_sub3_cov = g_assets["cover_sub_guoke_computational_chemistry_20261111.png"]

    guoke_articles = [
        {
            "title": "Nat. Commun. 顶刊精读 ｜ 缺陷碳桥联单原子 Ni 与 Ru 纳米颗粒构建高电流密度析氢电催化剂",
            "author": "国科低碳视界",
            "digest": "单极性脉冲电化学沉积构建超微 Ru 纳米颗粒与配位不饱和 Ni-N3 单原子协同催化体系，突破 1000 mA cm⁻² 超大工业电流密度析氢瓶颈。",
            "pillar_id": "literature_manuscript",
            "html_body": g_art1_html,
            "file_id": g_head_cov["file_id"],
            "cdn_url": g_head_cov["cdn_url"],
            "cover_name": g_head_cov["name"]
        },
        {
            "title": "科技要闻 ｜ 中国科学院大连化物所微反应器技术突破实现千吨级绿色甲醇电催化连续高效转化",
            "author": "国科低碳视界",
            "digest": "大连化物所团队研发三维微通道连续流动电催化反应系统，打破 CO2 电催化转化传质瓶颈，法拉第效率突破 82.5%，迈入千吨级工程量产时代。",
            "pillar_id": "industrial_rd",
            "html_body": g_art2_html,
            "file_id": g_sub1_cov["file_id"],
            "cdn_url": g_sub1_cov["cdn_url"],
            "cover_name": g_sub1_cov["name"]
        },
        {
            "title": "政策解读 ｜ 2026 年度科技部“氢能与储能技术”重点研发专项申报指引与企业产学研协同要点",
            "author": "国科低碳视界",
            "digest": "深入穿透科技部 2026 年度重点专项申报指南考核指标变革，聚焦工业级长周期稳定性评估标准与企业牵头联合体组建实战策略。",
            "pillar_id": "research_data",
            "html_body": g_art3_html,
            "file_id": g_sub2_cov["file_id"],
            "cdn_url": g_sub2_cov["cdn_url"],
            "cover_name": g_sub2_cov["name"]
        },
        {
            "title": "计算实战 ｜ CP2K 2025.1 表面析氢自由能（ΔG_H*）与火山型活性曲线自动化高通量计算教程",
            "author": "国科低碳视界",
            "digest": "手把手详解基于 CP2K 2025.1 混合高斯增广平面波（GAPW）算法与声子振动校正，自动化高通量推演析氢火山型活性曲线完整工作流。",
            "pillar_id": "computational_chemistry",
            "html_body": g_art4_html,
            "file_id": g_sub3_cov["file_id"],
            "cdn_url": g_sub3_cov["cdn_url"],
            "cover_name": g_sub3_cov["name"]
        }
    ]

    print("[*] Ingesting Guoke draft (update AppMsgId 100000255)...")
    res_g = build_multi_article_draft("guoke_lowcarbon", guoke_articles, update_appmsgid="100000255")
    print("[+] Guoke Ingest Result:", res_g)

    print("\n[2] Building Chenghue Draft...")
    c_figs = c_assets["figures"]
    chenghue_slot1_md = (
        CHENGHUE_SLOT1_TEMPLATE
        .replace("{{C_FIG1}}", c_figs["chenghue_2024_50182_fig1.png"])
        .replace("{{C_FIG2}}", c_figs["chenghue_2024_50182_fig2.png"])
        .replace("{{C_FIG3}}", c_figs["chenghue_2024_50182_fig3.png"])
        .replace("{{C_FIG4}}", c_figs["chenghue_2024_50182_fig4.png"])
        .replace("{{C_FIG5}}", c_figs["chenghue_2024_50182_fig5.png"])
    )

    c_art1_html = render(chenghue_slot1_md, metadata={"account_key": "research_subscription", "pillar_id": "literature_manuscript"})
    c_art2_html = render(CHENGHUE_SLOT2_MD, metadata={"account_key": "research_subscription", "pillar_id": "scientific_agents"})
    c_art3_html = render(CHENGHUE_SLOT3_MD, metadata={"account_key": "research_subscription", "pillar_id": "research_data"})
    c_art4_html = render(CHENGHUE_SLOT4_MD, metadata={"account_key": "research_subscription", "pillar_id": "computational_chemistry"})

    c_head_cov = c_assets["head_cover"]
    c_sub1_cov = c_assets["sub_covers"]["cover_sub_chenghue_scientific_agents_20261111.png"]
    c_sub2_cov = c_assets["sub_covers"]["cover_sub_chenghue_research_data_20261111.png"]
    c_sub3_cov = c_assets["sub_covers"]["cover_sub_chenghue_computational_chemistry_20261111.png"]

    chenghue_articles = [
        {
            "title": "Nat. Commun. 顶刊精读 ｜ 纯液态金属固-液界面晶体生长与非热激活成核动力学碰撞模型",
            "author": "成核生长",
            "digest": "超大规模分子动力学与机器学习序参量重构揭示纯金属固-液相界两步耦合机制，提出全新联合扩散/碰撞晶体生长解析动力学方程，终结经典百年理论争议。",
            "pillar_id": "literature_manuscript",
            "html_body": c_art1_html,
            "file_id": c_head_cov["file_id"],
            "cdn_url": c_head_cov["cdn_url"],
            "cover_name": c_head_cov["name"]
        },
        {
            "title": "显微学前沿 ｜ 原位冷冻球差校正扫描透射电镜（Cryo-STEM）实景捕捉非平衡态固液相界原子级预成核簇演化动态",
            "author": "成核生长",
            "digest": "超快毫秒深冷玻璃化制样与低剂量直接电子探测技术首次在真实原子尺度实景记录无序预成核团簇向晶核突变的二级相变全过程。",
            "pillar_id": "scientific_agents",
            "html_body": c_art2_html,
            "file_id": c_sub1_cov["file_id"],
            "cdn_url": c_sub1_cov["cdn_url"],
            "cover_name": c_sub1_cov["name"]
        },
        {
            "title": "基金指南 ｜ 2026 年度国家自然科学基金工程与材料科学部“金属结晶凝固与微观组织调控”核心评审导向解析",
            "author": "成核生长",
            "digest": "深度解析国家自然科学基金 E 科学部关于深过冷非平衡结晶、增材制造微熔池非平衡凝固及跨尺度物理相场建模的资助战略与函评要点。",
            "pillar_id": "research_data",
            "html_body": c_art3_html,
            "file_id": c_sub2_cov["file_id"],
            "cdn_url": c_sub2_cov["cdn_url"],
            "cover_name": c_sub2_cov["name"]
        },
        {
            "title": "模拟实操 ｜ LAMMPS 分子动力学模拟液态金属凝固形核过程：Voronoi 多面体拓扑结构与结晶序参量计算指南",
            "author": "成核生长",
            "digest": "手把手实战演示利用 LAMMPS 搭建纯金属深过冷等温结晶体系，结合 Voronoi 多面体拓扑指数与 Ovito 序参量定量提取相变转移动力学。",
            "pillar_id": "computational_chemistry",
            "html_body": c_art4_html,
            "file_id": c_sub3_cov["file_id"],
            "cdn_url": c_sub3_cov["cdn_url"],
            "cover_name": c_sub3_cov["name"]
        }
    ]

    print("[*] Ingesting Chenghue draft (update AppMsgId 100000276)...")
    res_c = build_multi_article_draft("research_subscription", chenghue_articles, update_appmsgid="100000276")
    print("[+] Chenghue Ingest Result:", res_c)

    print("\nAll drafts re-ingested under strict standards!")

if __name__ == "__main__":
    run()
