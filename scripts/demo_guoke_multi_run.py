from __future__ import annotations
import sys
import os
sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding='utf-8')
from pathlib import Path
from scripts.render_wechat import render
from scripts.multi_draft_builder import build_multi_article_draft

run_dir = Path("data/daily_runs/run_guoke_initial")
run_dir.mkdir(parents=True, exist_ok=True)

# 1. Prepare Slot 1: Header (Literature deep dive with math)
md_slot1 = r"""# 全固态电池界面传质微观机理与非经典演化认知

> 发展高能量密度与高本征安全的全固态锂电池是全球“双碳”交通能源转型的制高点。然而，固-固界面的空间电荷层极化、晶界枝晶穿透与接触应力退化，构成了制约其走向大规模实用的核心物理化学壁垒。近期微观跨尺度动力学模拟与原位球差电镜表征证实：固态电解质/电极界面的相变与成核生长，深刻遵循着有别于液态电解液的非经典传输规律。

---

## 1. 固-固界面的电化学拉锯战与临界晶胚形成

在固态电解质（如硫化物与卤化物）与金属锂界面的热力学接触中，由于化学势梯度的剧烈失配，相变与晶核析出被经典理论抽象为局部自由能差与弹性能能垒的代数和：

$$\Delta G(r) = -\frac{4}{3}\pi r^3 \Delta g_v + 4\pi r^2 \gamma + \frac{4}{3}\pi r^3 \Delta g_e$$

其中，$\Delta g_v$ 为相变体积自由能，$\gamma$ 为固态相界表面张力，$\Delta g_e$ 为由晶格错配引入的界面弹性应变能。弹性能惩罚的存在使得固态体系中的临界自由能垒 $\Delta G^*$ 和临界晶核尺寸 $r^*$ 较液相体系显著右移：

- 当核团尺寸 $r < r^*$ 时，巨大的应变能与表面能阻力占据主导，缺陷团簇更倾向于弹性回缩；
- 只有越过应变势垒临界尺寸 $r^*$，相变微畴才能持续铺展，进而决定界面阻抗的演化走向。

---

## 2. 界面修饰与等变机器学习力场的高效赋能

借助深度势能（DeepMD）与等变图神经网络，研究人员如今能够在纳秒尺度追踪百万原子级锂离子在硫化物/氧化物异质结界面的跳跃势垒，为人工亲锂界面层（SEI）设计提供直观定量判据。
"""

# 2. Prepare Slot 2: Sub 1 (Global tech news)
md_slot2 = r"""# 突破20%光电转化大关：全球低成本绿氢示范项目进入兆瓦时代

> 随着可再生能源电力成本持续下降，以电解水制氢为核心的“绿电制氢”产业正迎来全球化提速。欧洲与中东多国近期相继落地多个百兆瓦级电解槽集群，通过高效非贵金属催化剂与新型阴离子交换膜（AEM），单槽电耗首次突破至4.0度电每方氢的工业经济性红线。

---

## 1. 催化剂创新与低能耗电解突破

传统质子交换膜（PEM）高度依赖昂贵的铱、铂等贵金属催化体系。新一代高熵合金与表面局域微电场调控技术，使得廉价过渡金属复合氧化物在碱性及中性介质中展现出接近商业铂碳的高活性与耐久性。

## 2. 绿氢产业链的全球化协同

伴随国际航运绿色甲醇与绿氨订单爆发，绿氢就地转化与长途储运管道网络建设正形成跨区域协同，为重化工深度脱碳奠定坚实基石。
"""

# 3. Prepare Slot 3: Sub 2 (Policy guide)
md_slot3 = r"""# 基金申报风向标：国家自然科学基金双碳与储能专项核心要点

> 2026年度国家自然科学基金委员会围绕“双碳”战略基础研究领域，正式发布多个交叉前沿专项指南。本次指南突出强调“工程科学问题的本质物理化学机理探索”，全面破除单纯拼指标式的唯参数申报导向，鼓励青年学者在能源材料本征机理与数智化结合方向重点发力。

---

## 1. 四大优先资助方向深度聚焦

1. **变革性能源存储机制与新体系**：多价离子电池、高安全全固态储能与长时储能介质微观动力学；
2. **零碳/负碳化工过程新范式**：常温常压二氧化碳电催化还原与生物合成深度融合；
3. **极端工况材料服役与可靠性**：深海、深地、极地与空间极端环境下的材料退化与相变调控；
4. **科学智能体驱动的分子与材料研发**：AI for Science自主闭环发现平台。

## 2. 青年学者申报避坑与建议

申报书应强化科学假说的推演逻辑，重视“第一性原理+原位实验”的互相验证闭环，避免空泛堆砌概念与追热点式包装。
"""

# 4. Prepare Slot 4: Sub 3 (GitHub open-source tool)
md_slot4 = r"""# GitHub精选：面向双碳材料研发的高效DFT与分子动力学自动化工具

> 在计算化学与材料模拟领域，高通量工作流管理与自动化分析往往消耗科研人员大量机械劳动。近期在GitHub获得广泛关注的开源自动化套件，为材料高通量计算、构型检索与性能提取提供了轻量化全流程解决方案。

---

## 1. 核心功能与极简架构设计

该开源项目具备以下核心特性：

- **自动化晶体构型生成**：支持单胞扩胞、缺陷掺杂与表面吸附构型的全自动组合遍历；
- **多引擎无缝对接**：标准支持 VASP、CP2K、ORCA 等主流科研软件，自动生成收敛且规范的输入参数；
- **一键提取科研级图表**：自动解析能带、态密度（DOS/PDOS）与反应能垒，直出符合顶级期刊排版规范的矢量结果。

## 2. 快速部署与入门

通过简单的 pip 安装并配置环境变量，即可在个人工作站或超算集群上一键部署，极大缩减从构型设计到论文图表产出的时间周期。
"""

# Render and wrap
articles_data = [
    {
        "slot": 1,
        "type": "header",
        "title": "全固态电池界面传质微观机理与非经典演化认知",
        "digest": "聚焦固-固界面空间电荷层极化、晶界枝晶穿透与接触应力退化，解析固态电解质界面的相变动力学规律。",
        "html_body": render(md_slot1),
        "cover_path": "Nucleation/cover.png"
    },
    {
        "slot": 2,
        "type": "secondary",
        "title": "突破20%光电转化大关：全球低成本绿氢示范项目进入兆瓦时代",
        "digest": "电解水制氢迎来产业化提速，新型非贵金属催化剂助力单槽能耗突破经济性红线。",
        "html_body": render(md_slot2),
        "cover_path": "Nucleation/cnt_vs_twostep.png"
    },
    {
        "slot": 3,
        "type": "secondary",
        "title": "基金申报风向标：国家自然科学基金双碳与储能专项核心要点",
        "digest": "国自然基金委聚焦双碳基础研究，明确四大优先资助方向，全面破除单纯拼指标导向。",
        "html_body": render(md_slot3),
        "cover_path": "Nucleation/multiscale_nucleation_workflow.png"
    },
    {
        "slot": 4,
        "type": "secondary",
        "title": "GitHub精选：面向双碳材料研发的高效DFT与分子动力学自动化工具",
        "digest": "高通量工作流管理与性能提取开源套件，轻量化打通晶体构型遍历到论文图表产出全流程。",
        "html_body": render(md_slot4),
        "cover_path": "Nucleation/cover.png"
    }
]

print("Running Multi-Article Pipeline for 【guoke_lowcarbon】...")
res = build_multi_article_draft("guoke_lowcarbon", articles_data)
print("\nFinal Result:", res)
