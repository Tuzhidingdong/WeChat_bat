> **Archived snapshot — 2026-12-02.** Preserved for traceability only. This file is not the active agent policy, current setup guide, or implementation contract. For current navigation use AGENTS.md, docs/REPO_MAP.md, the canonical Skill entrypoint, and the task-specific current documents. Historical commands and assertions must be re-verified against root code before use.

---

# WeChat Agent Workspace Rules (项目工作区智能体规则)

This document defines the binding engineering rules, content standards, and security invariants for the WeChat Official Accounts Publishing & Automation system (covering 【国科低碳视界】 and 【成核生长】).
These rules stack cumulatively with the Antigravity Global Agent Rules.

---

## 1. Anti-Stale & Anti-Duplicate Content Protocol (防旧料复用与去重防重发硬性规范)

### 🚨 核心原则：零历史数据复用、零同质化变体、全源头实时发现
凡是为任何公众号生成日常草稿或正式推送内容时，**绝对禁止直接调取、复用本地历史缓存数据，严禁产生相同内容的重复推送或换皮/洗稿式变体！**

### 1.1 绝对禁止使用历史缓存旧料
- **源头全新获取**：每次生成必须从最新学术期刊端点、权威科技新闻源或最新基金申报指南重新开始选题检索；
- **历史数据封存**：本地 `data/literature_cache/` 中过往研究所下载的旧论文（如 Huo et al. 硅负极论文 `10.1038/s41563-023-01792-x` 等已使用素材），除作为只读比对靶标外，严禁作为新任务的生成源；
- **禁止模板化套话复用**：严禁复制历史生成草稿的段落、分析观点或行文框架来拼凑新文章。

### 1.2 三层物理去重与防碰撞过滤体系 (Triple Deduplication Barrier)
所有待提交生成的文章，必须通过 `scripts/dedup_checker.py` 进行前置核验，比对持久化发文历史底账（`data/editorial/history_ledger.json`）：
1. **文献 DOI / 来源 URL 100% 硬碰撞拦截**：
   - 凡 DOI 或权威原始链接在历史底账中已登记过的，0 容忍度永久排除，严禁二次作为主篇或核心素材推送；
2. **标题多阶相似度熔断（相似度阈值 $\ge 60\%$）**：
   - 剥离栏目前缀后，对核心题名执行 2-gram Jaccard 相似度与重合度分析；
   - 相似度 $\ge 60\%$ 的标题判定为同质化变体，直接触发熔断；
3. **正文 3-gram 指纹与哈希去重熔断（重合度阈值 $\ge 40\%$）**：
   - 基于纯文本去标点/HTML 标签后的 3-gram 滑动窗口特征集合计算 Jaccard 相似度；
   - 重合度 $\ge 40\%$ 或正文 SHA-256 哈希完全一致者，判定为洗稿/段落拼接，直接拦截。

### 1.3 双公众号跨账号正交独立铁律
- **选题绝对独立**：【国科低碳视界】（聚焦低碳化工、单原子催化、绿色氢能、电催化等）与【成核生长】（聚焦相变晶体生长、固态电解质、界面动力学、透射电镜等）必须保持各自领域专注度；
- **同日互斥与严禁串号**：同一天内两个账号的全部 8 篇文章必须 100% 正交独立，严禁将同一篇文献略作修改分别提交给两个账号，严禁互换 Slot 伪装差异化。

### 1.4 代码级运行时断言拦截
- 在 `scripts/multi_draft_builder.py` 提交草稿箱前的循环遍历中，强制执行：
  ```python
  is_dup, dup_reason = check_duplicate(art, account_name)
  if is_dup:
      raise AssertionError(f"[DUPLICATE / HISTORICAL DATA REUSE VIOLATION] Slot {idx+1} rejected:\n{dup_reason}")
  ```
- 违者在代码执行层面直接阻断并抛错，绝不允许绕过校验向微信后台推送草稿。

---

## 2. Mandatory Literature Research & Full-Translation Pipeline (论文精读与全文翻译硬性流程)

凡作为头条主篇（Slot 1）发布的“论文精读”类文章，必须完成以下处理阶段；详细数据契约见 docs/RESEARCH_ENGINE.md：

1. **R1 — 真实原文获取**：DOI / 元数据解析、期刊筛选、OA / 出版商端点及用户已配置的机构 WebVPN 访问，下载真实 PDF 并校验 %PDF- 标头。不得将网页摘要或 HTML 错误页当作论文原文。
2. **R2 — PyMuPDF 原生解构**：沿用现有 250 DPI PDF 解析、正文提取、复合图几何识别、图注拼接和子图识别，输出 full_text_extracted.md、full_paper_bundle.json 及可追溯图表素材。不得让 LLM 替代确定性 PDF/图表提取算法。
3. **R3 — 独立全文翻译 Worker**：调用预授权的 OpenCode Go Translator Worker，按原文实际章节和文本块完整翻译所有成功提取的实质性正文及图注。保留参数、单位、公式、变量、DOI 和图表编号；正文不输出文献引用编号/标记（如 [57]、[12, 13]、[57–60] 或上标引文数字），但不得误删化学方括号式、样品编号或科学符号。
4. **R4 — 翻译质量门禁**：程序检查章节/文本块覆盖、缺块/重复/截断、数值和单位差异、公式、DOI、图表编号及子图字母；Reviewer 检查科学语义。缺少文献引用标记不是缺漏，不得要求补回；仍存在或新增引用标记才应修复。前三轮 Reviewer FAIL 后，只有带完整文件哈希及分块来源凭据的三轮定稿状态可进入 Writer；该状态不得伪装为 Reviewer PASS。
5. **E1 — 公众号文章创作**：Writer 使用原文证据包和通过门禁的完整中文译文创作原创中文文章，不改变论文事实、因果关系和结论，不补造原文没有的实验条件或数据。
6. **E2 — 文章审查与排版**：Reviewer 审查科学事实、证据链、图表、内容安全、字数和格式；确定性 typesetter 负责图文装配、图注和 grounding 校验、封面隔离及素材上传。Reviewer FAIL 必须阻断该篇草稿交付。
7. **草稿交付**：只有研究资料、翻译、文章和草稿前置校验均通过后，才能进入账号级草稿交付流程。发布/群发权限仍按独立授权规则执行。

**保留原则：** 不重写 LiteratureHarvester、机构 WebVPN、LiteraturePdfExtractor / PyMuPDF、现有图表几何提取和 grounding assertions。先建立真实论文 Golden Regression Tests，再通过适配层接入统一编排。

**翻译产物：** 完整中文译文是内部科研资料，不是公众号文章本身；正文不保留文献引用编号/标记，缺少此类标记不得作为审核缺陷；DOI、化学方括号式、变量、参数、单位和图表/方程编号仍须准确保留。参考文献默认保留原文著录，补充材料翻译由明确配置决定。原始 PDF 与抽取结果不可被翻译或排版产物覆盖。

## 3. Global OpenCode Model Governance

All OpenCode Go Worker calls must use the shared project router. Do not hard-code model IDs or maintain role-specific model lists inside business modules.

- Refresh https://opencode.ai/inference/go/v1/models once per process/project run; validate the data array and unique model IDs.
- Preserve the complete catalogue at data/runtime/opencode/go_models_cost.json with a metadata/SHA-256 sidecar. Write atomically.
- On live-query failure, use the last valid cache and mark it stale. With no valid cache, stop before any Worker call.
- Filter by role capability first; rank eligible zero-cost models first, then authorized paid models by estimated task cost ascending.
- Unknown prices are never free. Include input, output, cache-read and cache-write rates in estimates.
- Paid fallback is disabled unless global and role switches, exact model allowlist and per-task USD ceiling are all configured. allow_over_limit is separate and defaults false.
- Record role, model, job, result, duration, catalogue source, estimate and returned usage. Never log prompts or credentials.
- New Translator, Recovery and Classification Workers must use scripts/opencode_model_catalog.py, scripts/opencode_model_router.py and scripts/opencode_usage.py.

See docs/MODEL_GOVERNANCE.md.

## 4. Pipeline Reliability & Fail-Closed Delivery

- Isolate state and artifacts by account and article. Failure in one account must not stop another account's run.
- Save checkpoints and input/output hashes. Resume only failed or stale stages; resume translation by section/chunk.
- Classify bounded retries: F1 network, F2 WebVPN/access path, F3 invalid source/PDF, F4 Worker/content, F5 unsafe recovery.
- Never replace a real paper with an abstract; preserve original PDF and extraction outputs.
- Draft creation is non-idempotent: reconcile draft list and ledger before retrying ambiguous creates.
- Require exactly one explicit AUDIT_STATUS: PASS before assembly. Missing, malformed, duplicated or FAIL verdicts block.
- Prefer 1+3 when four articles pass. Partial delivery follows account policy; never create filler or empty drafts.

See docs/PIPELINE_RECOVERY.md.

## 5. Multi-Article Draft Packaging & Word Count Redlines (多图文字数与结构红线)

- **草稿包规格**：标准 1 头条 + 3 次条 = 4 篇图文；
- **主篇（Slot 1）**：严格 $\ge 1500$ 汉字；
- **次篇（Slots 2-4）**：每篇严格 $\ge 1000$ 汉字；
- **署名规范**：自然真实三字姓名（`撰文：...  审核：...  编辑：...`），严禁带假角色或昵称修饰；
- **发布安全门禁**：后台草稿生成 100% 自动化，正式向粉丝群发必须由管理员在手机端手动确认。

---

## 6. Strict Image Naming & Zero-Fallback Cover Protocol (全要素命名与零回退封面物理规范)

### 4.1 全要素唯一命名空间三元规范（Strict Immutable File Naming Specification）
所有向微信公众平台素材库（`filepage`）上传的图片文件，**必须且只能**采用包含全局唯一上下文的结构化命名，严禁任何未包含 DOI、日期或栏目的通用文件名（如 `fig_*.png`）：
1. **文献正文插图**：
   - 命名格式：`paper_{account_key}_{doi_slug}_{date}_fig{idx}.png`
   - 示例：`paper_guoke_10_1038_s41467-024-46553-9_20261111_fig1.png`
   - 物理隔离：凡文件名以 `paper_` 开头或包含 `_fig` 者，在底层代码中硬编码标识为 `IS_PAPER_FIGURE = True`，永久封锁其作为封面的可能性。
2. **主篇头条专属封面 (2.35:1)**：
   - 命名格式：`cover_head_{account_key}_{doi_slug}_{date}.png`
   - 示例：`cover_head_guoke_10_1038_s41467-024-46553-9_20261111.png`
   - 规格：900×383 像素高科技横幅，严格与当日论文题名及作者单位绑定。
3. **次篇专栏专属封面 (1:1 正方形)**：
   - 命名格式：`cover_sub_{account_key}_{pillar_id}_{date}.png`
   - 示例：`cover_sub_guoke_industrial_rd_20261111.png`
   - 规格：500×500 像素模块化科技封面，按栏目体系独立设计，严禁使用任何正文文献插图。

### 4.2 零盲取封面物理断言（Zero Fallback Invariant）
- 彻底废除任何从素材库自动抓取、轮询历史素材填充封面的机制；
- 草稿打包函数 `build_multi_article_draft` 强制校验：输入的 4 篇文章必须全部显式提供合法的 `file_id` 与 `cdn_url`；
- 违者直接抛出 `AssertionError("[COVER_MISSING_ERROR] Slot X is missing explicit cover!")`，阻断向微信后台提交。


## Draft delivery invariants

- Both official accounts must use the shared `scripts/render_wechat.py` body renderer; account-specific branding belongs only in separately validated footer/profile-card components.
- Cover media is a distinct asset role. Before any draft save, compare the cover CDN identity and WeChat file ID against every body image; reject collisions.
- Persist a fingerprinted delivery intent before calling the non-idempotent WeChat draft-save endpoint. An ambiguous result must be reconciled against the draft box before retry; never blindly create a duplicate.
- A collection footer URL is only a reader-facing link. The authenticated editor can set each saved draft article's native collection; report `DRAFT_SELECTION_VERIFIED` only after saving and reopening the draft to read back the exact selection. This is not public album membership: do not report public membership until the article is published and the actual album listing is re-read.
- Reuse Writer slot files only when their input signature, prompt/model route, dependent source/translation/figure hashes, output hash and validation manifest all match.
- Keep per-account stage journals and preserve successful account/slot outputs when another account or slot fails.
- Do not equate a run journal with full automatic stage resume; document exactly which stages can be reused and which still restart.


## 7. Resumable Pipeline Operations (mandatory)

The literature-intensive daily workflow now creates one unique `run_id` per account invocation. Never identify a run by date alone and never resume the latest run implicitly.

- New run: `python scripts/run_daily_draft.py --account <account-key>`
- Resume exact run: `python scripts/run_daily_draft.py --account <account-key> --resume-run <run_id-or-exact-run-directory>`
- Unified entry: `python scripts/run_daily.py --workflow drafts --accounts <account-key> --resume-run <run_id>`
- The dual-account wrapper may resume only one account. `--accounts all` is invalid with `--resume-run`.
- Reuse requires the recorded input signature plus valid output-file sizes and SHA-256 hashes. Re-run dedupe/preflight immediately before delivery.
- Translation chunks, Translator Reviewer, Writer slots and article Reviewer persist their OpenCode job IDs. Reattach to the same nonterminal job; do not submit a duplicate because the local process ended.
- A worker `starting` record without a job ID and a WeChat draft `SUBMITTING` / `OUTCOME_UNKNOWN` state require reconciliation. Never guess whether a remote side effect occurred.
- When an `appmsgid` is known, resume only post-save operations against that same draft. Never create another bundle to repair collection selection.
- Public publication and fan mass-send remain outside the automated resume path.

A process-wide run lease prevents concurrent resumes of the same run. A crashed same-host process lease is reclaimed only after its PID is confirmed gone; cross-host or unreadable leases fail closed.

The state schema, invalidation rules, operator recovery procedures and interruption test checklist are defined in [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md).
