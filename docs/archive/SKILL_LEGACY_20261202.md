> **Archived snapshot — 2026-12-02.** Preserved for traceability only. This file is not the active agent policy, current setup guide, or implementation contract. For current navigation use AGENTS.md, docs/REPO_MAP.md, the canonical Skill entrypoint, and the task-specific current documents. Historical commands and assertions must be re-verified against root code before use.

---

---
name: wechat-control
description: "Source-backed AI/science editorial research, Chinese WeChat article drafting, formatting, multi-article draft creation, and OpenCode Go Worker orchestration. Use for content preparation and draft-only WeChat Official Account workflows. Never publish, schedule publication, or mass-send."
---

# WeChat_control — Multi-Account Daily Science Publishing & Automation

## Mission

Operate a source-first editorial and multi-article draft workflow for the two configured WeChat Official Accounts. The recommended single entry point is `python scripts/run_autonomous.py`: it runs both accounts sequentially, uses free-first OpenCode Go Translator/Writer/Reviewer routes, verifies saved drafts and native collection selections, and persists resumable run records. Before a first run or after changing local runtime/configuration, run `python scripts/run_autonomous.py --preflight-only` and inspect `data/autonomous_runs/preflight_last.json`; this validates the environment without dispatching Workers or creating drafts. It is explicitly draft-only: no public publication, scheduled publication, fan mass-send, or external scheduler is part of this Skill.

This is not a content-spinning tool. For academic deep-read tasks, the workflow creates a complete Chinese academic translation as an internal research artifact; that translation is separate from the draft article and must not be copied wholesale into it. Draft articles must remain original Chinese synthesis, preserve source attribution, distinguish source facts from editorial analysis, and respect source copyright and access terms.

## Hard execution boundary — draft only

The Skill may create, save, reopen and verify drafts and collection assignments. It must never invoke:
- public publication or one-click publication;
- scheduled publication or operating-system/cloud scheduling;
- fan mass-send or broadcast;
- legacy dispatch scripts that perform those actions.

Keep all publish/mass-send/scheduled flags disabled in local account configuration. Do not infer permission from `publish_mode`.

---

## Multi-Account Architecture & Authentication

Accounts are registered in `config/accounts.json` with dedicated persistent browser profiles:
- **Profile 1**: `data/browser-profiles/research_subscription` (Account: 【成核生长】)
- **Profile 2**: `data/browser-profiles/guoke_lowcarbon` (Account: 【国科低碳视界】)

### Headless Persistent Profile & Authentication Safety
1. **Reuse Existing Profile Only**: Launch Edge headlessly with the account's existing persistent context (`msedge`, `channel='msedge'`). Verify the configured account identity before any draft operation. Never clear, recreate, clone, or silently replace a Profile.
2. **Expired Session Means Stop**: If authentication is missing/revoked, a QR/2FA challenge appears, or the configured account identity cannot be verified, mark that account as `SESSION_EXPIRED` or `ACCOUNT_IDENTITY_MISMATCH` and stop before creating or modifying drafts. Do not extract/crop QR codes, save QR images, open a headed browser, trigger a login flow, or ask the user to scan automatically.
3. **One-Time Manual Reinitialization Only With Authorization**: Initial Profile setup or re-login after a genuine server-side revocation is a separate, user-authorized operation. Preserve the same Profile directory and existing browser data; proceed with a manual login only after explicit authorization. Daily scheduled runs must never enter this path.
4. **Session Preservation**: Cookies and local storage remain in `data/browser-profiles/<account_key>`. A failed preflight must not clear, recreate, replace, or deliberately alter Profile authentication data, and must never silently switch account identity.

---

## 1 Header + 3 Sub Multi-Article Creation Protocol

WeChat supports multi-article draft bundles. This Skill prepares a four-article draft package only:
- **Bundle Structure**: Exactly **1 Header Article (头条)** + **3 Secondary Articles (次条)** = 4 articles total.
- **Header Slot (Slot 1)**: Focuses on deep academic research, foundational literature, or breakthrough discoveries with mathematical/computational modeling.
- **Secondary Slots (Slots 2-4)**: Focus on global technology news, national funding & policy guidelines, and GitHub open-source scientific tools.

### Word Count Invariants (严格字数红线)
To guarantee publication-grade depth and avoid shallow content:
- **Header Article (主篇 Slot 1)**: Strictly **>= 1500 Chinese characters** (深度学术综述、前沿文献精读、全景机制解析).
- **Secondary Articles (次篇 Slots 2-4)**: Strictly **>= 1000 Chinese characters each** (前沿全球要闻、国自然/重点专项深度申报指南、高星开源科研工具实操教程).
- **Automated Gate**: Both OpenCode Worker prompts and the daily automation pipeline (`scripts/run_daily_draft.py`) enforce this rule via `count_chinese_chars()`. If any article falls short, it must be expanded prior to backend ingestion.

### High-Impact Headline & Attribution Standards (国内高传播力标题与真实著录规范)
1. **Scholar & Journal Headline Syntax**:
   - Primary format: `[知名学者/权威团队] 等人 [顶刊名称/重大成果]：[核心发现与机理]` (e.g. `清华大学张强团队最新 Nature Energy：揭示全固态锂电池界面非经典演化动力学`).
   - Strongly resonates with domestic researcher circles and significantly elevates Click-Through Rate (CTR).
2. **Authentic Academic Citations (文献/项目真实著录)**:
   - Articles must feature clean metadata blocks (`文献信息：`, `项目信息：`, `文件信息：`) citing real authors (e.g. 马骏，张强 等), real journals, authentic DOIs (e.g. `10.1038/...`), and official GitHub repositories.
   - **Zero Prompt Tips**: Exclude all artificial "微信不支持外链" or "长按复制" notes.
   - **Strict Zero Disclosure**: NEVER disclose or mention private personal handles (e.g. user GitHub account) or local disk directory paths.
3. **Clean Human By-lines (自然学术落款署名)**:
   - Use clean, realistic 2-3 character human names without artificial nicknames or parenthetical roleplay decorators:
     `撰文：林晨    审核：张斌    编辑：沈青`
   - Rendered in a clean, subtle centered footer box.

### Solidified Native Session Ingestion Protocol (`scripts/multi_draft_builder.py`)
DOM clicking on `#js_add_appmsg` is brittle due to modal cropping dialog footers intercepting mouse clicks and dynamic `js_readonly` timing locks. The solidified pipeline uses direct in-page session injection:
1. **Atomic Ingestion**: Once the Playwright session navigates to WeChat Home/Draft Box, it executes an in-page `window.fetch('/cgi-bin/operate_appmsg?t=ajax-response&sub=create&type=77&token=' + token, ...)` with full multipart form data.
2. **Zero DOM Flakiness**: All 4 articles (1 Header + 3 Sub) are committed simultaneously in ~200ms with `ret: '0'`.
3. **In-Place Draft Update (`sub=update`)**: When updating or fixing existing drafts, supports `update_appmsgid` parameter with `sub=update` and `isnew=0` to hot-update drafts directly in WeChat draft box without spawning duplicate draft cards. `scripts/dedup_checker.py` provides `ignore_appmsgid` parameter to prevent false-positive self-collision against history ledger.
4. **Cover & Media Binding**: Automatically queries existing library media via `/cgi-bin/filepage?type=2` or uploads covers headless, binding `fileid{i}` and `cdn_url{i}` to each article slot without UI dialog interference.
5. **Draft Verification**: Reads the draft list, takes high-res screenshots of the generated 4-article card, and deletes any stale single-article test drafts.

---

## Scientific Formula & Mathematical Rendering Engine

WeChat ProseMirror strips `<script type="math/tex">` and does not support MathJax or MathML. The engine (`scripts/render_wechat.py`) translates LaTeX into native inline-block HTML formula cards:
- **Display Math (`$$...$$`)**: Converted into centered container cards with `border-left: 3px solid #0052d9`, background `#f9fbfd`, font-family `Cambria, "Times New Roman", serif`, and proper vertical fraction alignment.
- **Delimiter Unpacking & Boundary Protection**: Formally unpacks and strips LaTeX dynamic delimiters `\left( ... \right)` $\to$ `(...)`, `\left[` ... `\right]` $\to$ `[...]`, `\left\{` ... `\right\}` $\to$ `{...}`, and cleans dangling `\left.`/`\right.`. Applies negative lookahead assertion `(?![a-zA-Z])` on all short commands to eliminate collisions (such as `\le` accidentally matching the prefix of `\left`).
- **Text & Roman Macro Cleaning**: Automatically unescapes `\text{...}`, `\mathrm{...}`, `\rm{...}`, `\operatorname{...}` into clean plaintext (e.g. `G_{\text{slab}}` $\to$ `G<sub>slab</sub>`).
- **Greek & Mathematical Operators**: Comprehensive mapping of `\Delta`, `\pi`, `\gamma`, `\alpha`, `\beta`, `\sigma`, `\nabla`, `\int`, `\infty`, `\sum` $\to$ `∑`, `\prod` $\to$ `∏`, `\partial` $\to$ `∂`, etc.
- **Superscripts & Subscripts**: Converted to `<sup>...</sup>` and `<sub>...</sub>` (e.g. `r^*` $\to$ `r<sup>*</sup>`, `\Delta G^*` $\to$ `ΔG<sup>*</sup>`, `\Delta g_v` $\to$ `Δg<sub>v</sub>`, `N_i` $\to$ `N<sub>i</sub>`).
- **Robust Cross-Platform Inline Table Fractions**: Converts `\frac{a}{b}` into native micro-tables (`<table style="display:inline-table;vertical-align:middle;border-collapse:collapse;margin:0 4px;border:none;background:transparent;">` with `border-bottom: 1.5px solid #1c2e2a` on numerator cell), completely preventing WeChat ProseMirror from collapsing fractions into concatenated adjacent numbers (e.g. preventing `\frac{1}{2A}` from collapsing into `12A`).
- **Inline Asterisk Protection**: Protects inline math (`$r^*$`) before Markdown regex runs, preventing WeChat or Markdown parsers from treating `*` as italics.

---

## Four-Dimensional Micro-Tagging & UCB Traffic Optimization

Configured in `config/topics_taxonomy.json` across 6 core pillars (GitHub tools, Literature, Global news, Policy, Sci-Tech gossip, Industrial applications):
- **Dimension 1 (Domain)**: E.g., `SolidState_Battery`, `Green_Hydrogen`, `DFT_Simulation`, `Biocat_CO2`.
- **Dimension 2 (Angle)**: `Breakthrough_Claim`, `Mechanism_Demystified`, `Debunking_Pitfalls`, `Funding_Guide`.
- **Dimension 3 (Headline Syntax)**: `Colon_DualPhrase`, `HowTo_Actionable`, `Question_Provocative`, `Number_Listicle`.
- **Dimension 4 (Sentiment Archetype)**: `Objective_Pragmatic`, `Urgent_Warning`, `Inspiring_Visionary`, `Provocative_Critique`.

### UCB (Upper Confidence Bound) Rotator (`scripts/topic_rotator.py`)
Computes composite score for every topic candidate:
$$\text{Score} = \text{MeanReward} + c \sqrt{\frac{\ln(N + 1)}{n + 1}} + \text{DomainWeight} + \text{AngleWeight}$$
- Balances high-performing historical topics (Exploitation) with under-explored niches (Exploration).
- The draft-only autonomous controller does not invoke post-publish analytics or any public-delivery workflow.

---

## OpenCode Go Role-Based Worker Delegation (Deterministic + LLM Hybrid)

Every OpenCode Go Worker call uses the project-wide Model Governance layer:

- **Model catalogue:** query the live Go model directory once per process/project run; retain the complete payload and last-good snapshot.
- **Free-first routing:** eligible confirmed-zero-cost models come first; authorized paid models follow in ascending estimated task cost.
- **Paid-call guard:** paid fallback is disabled by default. It requires a global switch, role switch, exact paid-model allowlist and per-task USD ceiling in local policy.
- **Role separation:** Translator, Writer, Reviewer, Recovery and Classification share the same catalogue/router/usage modules with role-specific token estimates and capability filters.
- **Usage ledger:** record model ID, role, job ID, state, elapsed time, catalogue source, estimated cost and Worker usage. Never log prompts or credentials.

Translator, Writer and Reviewer all use the shared live model catalogue and role-specific free-first router. The full translation pipeline and `run_autonomous.py` controller are implemented; their qualification status must be based on current CI and local end-to-end evidence.

Local configuration: copy config/opencode_models_policy.example.json to the gitignored config/opencode_models_policy.json. See docs/MODEL_GOVERNANCE.md.

- **0-Token Local Computing:** UCB, deduplication, PyMuPDF extraction, deterministic figure grounding and WeChat typesetting remain Python/code-owned.
- **Dedicated Translator:** academic deep-read tasks require a separate section/chunk full-text Translation Worker and standalone Full Translation Package.
- **Writer:** creates original Chinese WeChat articles using the evidence package and a QC-passed translation package for paper tasks.
- **Reviewer:** emits AUDIT_STATUS: PASS or AUDIT_STATUS: FAIL. Exactly one explicit PASS is required before article assembly.
- **File-Drop Pattern:** Worker outputs are written to project artifacts rather than copied through the supervisor conversation.

---

## Anti-Stale & Anti-Duplicate Content Protocol (防旧料复用与去重防重发硬性规范)

### 🚨 核心原则：零历史数据复用、零同质化变体、全源头实时发现
凡是为任何公众号生成日常草稿或正式推送内容时，**绝对禁止直接调取、复用本地历史缓存数据，严禁产生相同内容的重复推送或换皮/洗稿式变体！**

### 1. 绝对禁止使用历史缓存旧料
- **源头全新获取**：每次生成必须从最新学术期刊端点、权威科技新闻源或最新基金申报指南重新开始选题检索；
- **历史数据封存**：本地 `data/literature_cache/` 中过往研究所下载的旧论文（如 Huo et al. 硅负极论文 `10.1038/s41563-023-01792-x` 等已使用素材），除作为只读比对靶标外，严禁作为新任务的生成源；
- **禁止模板化套话复用**：严禁复制历史生成草稿的段落、分析观点或行文框架来拼凑新文章。

### 2. 三层物理去重与防碰撞过滤体系 (Triple Deduplication Barrier)
所有待提交生成的文章，必须通过 `scripts/dedup_checker.py` 进行前置核验，比对持久化发文历史底账（`data/editorial/history_ledger.json`）：
1. **文献 DOI / 来源 URL 100% 硬碰撞拦截**：
   - 凡 DOI 或权威原始链接在历史底账中已登记过的，0 容忍度永久排除，严禁二次作为主篇或核心素材推送；
2. **标题多阶相似度熔断（相似度阈值 ≥ 60%）**：
   - 剥离栏目前缀后，对核心题名执行 2-gram Jaccard 相似度与重合度分析；
   - 相似度 ≥ 60% 的标题判定为同质化变体，直接触发熔断；
3. **正文 3-gram 指纹与哈希去重熔断（重合度阈值 ≥ 40%）**：
   - 基于纯文本去标点/HTML 标签后的 3-gram 滑动窗口特征集合计算 Jaccard 相似度；
   - 重合度 ≥ 40% 或正文 SHA-256 哈希完全一致者，判定为洗稿/段落拼接，直接拦截。

### 3. 双公众号跨账号正交独立铁律
- **选题绝对独立**：【国科低碳视界】与【成核生长】必须保持各自领域专注度；
- **同日互斥与严禁串号**：同一天内两个账号的全部 8 篇文章必须 100% 正交独立，严禁将同一篇文献略作修改分别提交给两个账号，严禁互换 Slot 伪装差异化。

### 4. 代码级运行时断言拦截
- 在 `scripts/multi_draft_builder.py` 提交草稿箱前的循环遍历中，强制执行：
  ```python
  is_dup, dup_reason = check_duplicate(art, account_name)
  if is_dup:
      raise AssertionError(f"[DUPLICATE / HISTORICAL DATA REUSE VIOLATION] Slot {idx+1} rejected:\n{dup_reason}")
  ```
- 违者在代码执行层面直接阻断并抛错，绝不允许绕过校验向微信后台推送草稿。

---

## Mandatory Literature Research, Full Translation & Editorial Pipeline

For every academic deep-read article (Slot 1), the following stages are mandatory. This replaces the older three-stage wording that conflated semantic translation with deterministic typesetting.

1. **R1 — Authentic paper acquisition** (scripts/literature_harvester.py): resolve DOI and metadata, apply journal rules, check OA and publisher endpoints, retain the configured institutional WebVPN access route, download the authentic PDF, and validate its %PDF- signature.
2. **R2 — Deterministic PDF-native extraction** (scripts/literature_pdf_extractor.py): use PyMuPDF to extract text, figures, captions and subpanel inventories; retain the original PDF and raw extraction outputs. Do not ask an LLM to infer figure geometry, invent missing panels, or fill unreported experimental conditions.
3. **R3 — Complete academic translation**: a dedicated OpenCode Go Worker role (translator) translates all successfully extracted substantive paper sections and figure captions into Chinese. It must work section by section / chunk by chunk, preserve quantitative values, units, formulas, symbols, citations and figure/table references, and save a standalone full translation. This is not the Writer role and must not be replaced by an article-writing prompt.
4. **R4 — Translation QA**: deterministic coverage and structure checks plus Reviewer semantic checks. Detect missing/duplicate chunks, truncation, numeric/unit/formula/citation/figure-reference differences and subpanel mismatches. A failed or incomplete translation cannot be passed to the Writer as complete.
5. **E1 — Editorial writing**: the Writer uses both the Paper Evidence Package and QC-passed Full Translation Package to create original Chinese WeChat content. It may select, explain and reorganize supported findings, but may not invent scientific facts or publish a whole-paper translation as the article.
6. **E2 — Article review and deterministic typesetting**: Reviewer audits scientific grounding, content safety, length, figures and formatting. literature_typesetter.py remains responsible for deterministic caption/layout/grounding support, not full natural-language body translation. AUDIT_STATUS: FAIL must block draft delivery.

### Translator / Writer / Reviewer role separation

- **Translator:** full, faithful internal academic translation; section/chunk outputs and translation manifest.
- **Writer:** original reader-facing article based on evidence and a complete approved translation.
- **Reviewer:** translation and article quality gates with machine-readable PASS / FAIL and actionable locations.
- Daily automation uses configured and pre-authorized OpenCode Go models and bounded fallback; it should not ask the user to approve every normal Worker invocation. If all authorized fallbacks fail or the result cannot be safely validated, stop that paper and use the configured replacement/recovery policy.

### PDF-native extraction remains deterministic

The current PyMuPDF engine remains responsible for page text blocks, figure geometry inference from vector/raster content, high-resolution composite figure export (250 DPI), figure-caption matching and subpanel inventories. It must preserve its existing proven behavior and be protected by Golden Regression Tests before integration changes.

### Translation artifacts and resumability

Store translation outputs separately from the source PDF and extraction bundle. The target package includes:

- translation_manifest.json with paper/source hashes, extractor and prompt versions, section/chunk IDs, model/task identity, attempts, hashes and QC status;
- one translated file per actual source section/chunk;
- figure_captions_zh.md;
- full_translation.md;
- translation_review.json.

Split by actual section and context budget, not by silently truncating the first fixed number of characters. Save each successful chunk and resume only failed, missing or stale chunks. Keep references and source identifiers traceable. Complete details and the target directory contract are documented in docs/RESEARCH_ENGINE.md.

### Figure grounding, covers and WeChat typesetting

- Figure order must remain 1..N; captions must preserve the original figure and allowed subpanel labels without omissions or inventions.
- Existing grounding assertions and deterministic repair helpers in literature_typesetter.py remain useful for structural verification; their term substitutions and caption synthesis do not count as full academic translation.
- The dedicated academic cover must remain separate from paper figures. Never fall back to a body figure as the article cover; the required cover file_id and CDN URL must be explicit.
- Preserve the current typography requirements: 图 X ｜ 标题, separate bold caption title and regular-weight subpanel detail, justified Chinese text, and protected punctuation/line breaking.
- Upload body figures and covers through the configured WeChat media path and retain their source-to-CDN mapping.

### Current implementation status — distinguish baseline from this branch

The original main-branch implementation truncated full_text_extracted.md to the first 32,000 characters and injected that partial text into the Slot 1 Writer prompt. This PR branch removes that path for academic deep-read tasks and adds a separate Translation Worker before Writer.

Current branch behavior:
- Translate the complete extracted full_text_extracted.md in paragraph/character-bounded chunks.
- Save each successful chunk and its input/output hashes, model ID and Worker Job ID; resume verified chunks after interruption.
- Translate figure captions separately while retaining FIGURE_ID and allowed subpanel inventory.
- Produce full_translation.md, figure_captions_zh.md and translation_manifest.json.
- Run numeric-token checks and require exactly one Reviewer TRANSLATION_STATUS: PASS before Writer can proceed.
- Writer requires both complete translation files; it no longer receives a fixed first-32,000-character source excerpt.
- The final article Reviewer still requires exactly one AUDIT_STATUS: PASS before assembly.

Remaining qualification limits:
- Chunking is paragraph/character based; stable Abstract/Introduction/Methods section mapping is not yet implemented.
- Deterministic checking currently focuses on number-token retention. Units, formulae, references and meaning require broader checks and real-paper reviewer qualification.
- Translation and pipeline-resume unit tests are present. Qualification status must be taken from the latest CI run and local test output; do not infer test success from the presence of test files.
- Existing WebVPN, DOI, PyMuPDF extraction, figure geometry and evidence-grounding algorithms have not been rewritten; Golden Regression Fixtures and live dual-account qualification remain outstanding.


## Daily Scheduled Execution & Safety Invariant

- **Supported entry points**: A manual double-click of `Run_WeChat_Drafts.bat` or the installed Windows Task Scheduler entry at 01:00 starts the same Python `scripts/run_autonomous.py` controller.
- **Legacy per-account entry point**: `scripts/run_daily_draft.py` remains an internal pipeline component and recovery utility; do not use it as the overall dual-account controller.
- **Windows scheduler**: `scripts/Install_WeChat_Drafts_Task.ps1` installs only `WeChat_Drafts_Autonomous_0100`. The user must remain signed in; a locked screen is supported. `scripts/Uninstall_WeChat_Drafts_Task.ps1` removes only this task.
- **Draft-only invariant**: The supported workflow stops after the saved draft and configured collection selections are verified. Do not publish to the public account, schedule publication, or mass-send under any circumstances.

---

## Git Synchronization

Repository: `https://github.com/Tuzhidingdong/WeChat_control.git`
Whenever scripts, models, configs, or skill documentation are updated, commit and push to Git.


## Resumable daily workflow (mandatory)

- A normal invocation creates a new unique account-scoped run under `data/daily_runs/YYYY-MM-DD/<account_key>/<run_id>/`.
- When the controller stops or fails, restart `python scripts/run_autonomous.py`; it discovers and resumes the single incomplete Controller Run automatically.
- If multiple incomplete Controller Runs exist, specify `--resume-run <exact-controller-run-directory>`.
- The Controller resumes the original account-scoped `PipelineRunStore` IDs internally. Do not launch `run_daily_draft.py`, `run_daily.py`, or the dual-account wrapper as a competing top-level controller.
- Resume reuses a stage only when its input signature and every recorded output hash/size match. A stage status without valid artifacts is not sufficient. Dedupe/preflight always reruns against the current history ledger.
- Translation chunks, translation review, Writer slots and final Reviewer jobs persist input signatures and OpenCode job IDs. Reattach to the exact nonterminal job; never dispatch a duplicate merely because the supervisor process exited or a polling timeout occurred. A `starting` record without a job ID is an ambiguous local CLI dispatch and requires inspection of its exact CLI job record; never submit a duplicate.
- The remote WeChat draft ledger is authoritative for create operations. `SUBMITTING` / `OUTCOME_UNKNOWN` blocks another create until the operator reconciles the correct account's draft box. If appmsgid is known, resume only the post-save action against that draft. Do not recreate an already saved bundle.
- Media upload recovery uses the deterministic media filename to reconcile the existing WeChat media library before uploading again.
- Publication, scheduled publication and fan mass-send are prohibited and are not part of the supported Skill workflow.
- Full operating contract, state definitions, CLI and interruption test sequence: [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md).

## Draft delivery correctness (current branch)

- Both accounts share the same `render_wechat.py` body style; only account-specific collection links and native profile cards may differ.
- The draft adapter rejects a cover CDN resource or WeChat file ID reused in a body image.
- A fingerprinted delivery ledger is written before the WeChat save request. Ambiguous responses block retries until draft-box reconciliation; confirmed draft IDs are reused rather than creating duplicates.
- The per-account workflow now creates a unique `run_id`, uses hash-verified stage checkpoints, and requires an exclusive process lease. Resume is explicit via `--resume-run`; translation chunks, Writer slots and Reviewer jobs reattach by saved OpenCode job ID. See [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md) for reuse/invalidation rules and remote-side-effect limits.
- Writer slot reuse requires a matching input signature and output hash; an old file passing only length checks is not reusable.
- Native draft collection assignment uses `scripts/native_collection_assigner.py` after a confirmed save: choose the exact mapped collection for each article in the authenticated editor, save, reopen the same draft, and read each selection back. Live selectors must be configured from `inspect-editor` in local `config/browser.json`; missing/ambiguous selectors keep the already-saved draft pending and never trigger a second create. `DRAFT_SELECTION_VERIFIED` means persisted draft-editor selection only. Public album visibility is not checked and remains outside this draft-only workflow.
- The autonomous Controller is a one-shot process started either manually or by Windows Task Scheduler; Python owns retries, local CLI Worker reconciliation, checkpoints and recovery after process restart.

See [docs/DELIVERY_SAFETY.md](docs/DELIVERY_SAFETY.md) and [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md).


## Autonomous Controller and recovery contract

Run the supported dual-account workflow with:

```powershell
python scripts/run_autonomous.py
```

The Python process owns the full workflow after this one startup. It runs accounts sequentially, reuses the existing `PipelineRunStore` and `DraftDeliveryLedger`, saves account-isolated state, and discovers one incomplete Controller Run on the next invocation. If multiple incomplete runs exist, stop and specify `--resume-run` with the exact controller directory.

Worker output delivery requires a staging file plus a matching ready marker bound to role, model and input signature. Python verifies the marker and snapshots the artifact atomically. `ARTIFACT_READY_UNCONFIRMED` allows safe downstream consumption but does not imply CLI Job completion. Continue tracking the same local CLI Job ID, PID and Session ID until its process/session export proves a terminal state. An uncertain dispatch with no Job ID must never be started again automatically.

Native collection assignment must follow the confirmed editor sequence for each article:
1. Click `下一步`.
2. Click `更多设置`.
3. Click `合集`.
4. Select exactly one matching existing collection and confirm.
5. Save and reopen the draft, then read back the selected collection.

The default exact-text locators for `下一步` and `更多设置` are uniqueness-checked. If a selector is ambiguous, unavailable or not enabled, stop without guessing. Preserve the already-created draft; retry only the post-save collection operation.
