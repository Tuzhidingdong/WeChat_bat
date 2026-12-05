# Agent Field Notes — research_subscription / v2.4.4 全流程（2026-12-04）

范围：research_subscription 流水线在 v2.4.4 CLI 下的排障与最小化本地修复记录。
红线：不改 .env / Cookie / Edge Profile；不碰 guoke；不清理 2026-12-03 旧桌面 OpenCode 进程；paid_fallback_enabled 保持 false。

## 环境基线
- 分支：fix/vision-model-selection-local-closure-20261203（起始 HEAD d93044e，目标 e76a2a7）
- CLI：`C:\Users\Administrator\AppData\Roaming\ai.opencode.desktop\cli\2.4.4-x64\opencode-cli.exe`
- 策略：5 个 nvidia 免费主力 + 第 6 顺位 `opencode-go/iceman-contributor-free`；paid_fallback=false，allowed_model_ids=[]

## 历史观察（本文件创建前，来自会话上下文）
- fcc67ee 前：v2.4.4 `api --standalone` 目录响应为空 → preflight 拒绝；fcc67ee 加非 standalone 回退后修复。
- 20261204T202701 run：Stage 6 失败，nvidia 主力 1.1-1.5s/0 tokens 失败，根因 `MODEL_NOT_AUTHORIZED_PRE_SUBMISSION (selected_model_not_in_authorized_snapshot)`，未创建 CLI Job；Channel B writer job cli-57ad686… 未达终态；Channel A 旧 job cli-437ce2… supervisor_attempt_id_mismatch。
- d93044e run（20261204T210317）：Writer 降级至 Attempt 39/67，多模型空输出 120s 冷却；translator 停在 body 1/20；`[Worker 超时熔断] writer_wall_timeout_after_360s` 后 `cancel_worker` 异常 `name '_OpenCodeCLIClient__worker_artifact_identity' is not defined`（标注“继续降级”）。该 run 被用户要求停止。

## 本次运行事件记录（持续追加）

### 21:00 左右 — Step 1 同步 e76a2a7
- shell `git fetch` 到 GitHub 连续多次失败（`Recv failure: Connection was reset` / `Failed to connect to github.com:443`），但 `webfetch` 可访问 GitHub。
- 通过 webfetch 取得 `https://github.com/Tuzhidingdong/WeChat_bat/commit/e76a2a7.patch`，内容为：将 `opencode_cli_runner.py` 中 `__worker_artifact_identity` 重命名为 `_worker_artifact_identity`（2 处，NameError 修复）+ 新增 1 条单测。
- 本地按 patch 手工应用两处代码修改与测试：应用前 blob 哈希 `660f6d7`/`9b91157` 与 patch 的 old index 完全一致；应用后 `27232d7`/`dfea2e1` 与 patch 的 new index 完全一致 → 工作树与上游 e76a2a7 完全一致。
- 按 patch 头部作者/日期重建 commit（author/committer=Tuzhidingdong <112394322+Tuzhidingdong@users.noreply.github.com>, date=1796392198 +0800, message 同 patch subject），`git commit-tree` + `git update-ref HEAD`，得到 SHA `e76a2a79b53eacbc3a1fb1cc269d93f4b521bb2f`，`git rev-parse --short HEAD` = `e76a2a7`。未使用 `git reset --hard` / `git clean`。
- 结论：等价于 fast-forward 到上游 e76a2a7；shell 网络恢复后可直接 `git fetch` 验证（预期无 diff）。
- 策略确认：`config/opencode_models_policy.json` == example，`paid_fallback=false`，`allowed_model_ids=[]`，preferred=5 nvidia + iceman-contributor-free；CLI 路径仍为 v2.4.4-x64。
- 归档：`data/autonomous_runs/2026-12-04/20261204T210317-ae092057` → `_archived/`；`data/daily_runs/2026-12-04/research_subscription/20261204T210317-4d5c83ca` → `data/daily_runs/_archived/research_subscription/`；guoke 未动。
- 定向单测（e76a2a7）：`test_vision_model_router_project_shape.py + test_slot_wide_reconciliation_issue45.py` → 32 passed。
- 21:55:53 启动 BAT：`logs/launcher/issue13_research_e76a2a7_20261204T215553.log`；Pipeline `20261204T215605-e509efc1`；Preflight PASSED / SESSION_READY_ACCOUNT_VERIFIED。

### 22:04 — 失败 #1（Stage 6，authorization_context 元数据冲突）与修复 #1
- 错误：`RuntimeError: Translator checkpoint body_0001_bc1a4fb537 conflicts with CLI Job cli-0dfe506e602248b2a2de10d2145e0f3c field authorization_context.`（worker_orchestrator.py:3918）
- 证据：`chunks_manifest.json` 的 checkpoint `authorization_context.catalog_fetched_at=2026-12-04T13:03:27+00:00`；job.json 为 `13:05:38+00:00`；其余字段（allowed_model_ids、policy_fingerprint 2a75a55a…、catalog_snapshot_sha256 26ea847d…、task/agent hashes）完全一致。CLI job events.jsonl 末行 `step_finish(reason=stop)` 有完整译文文本，`stderr.log` 0 字节。job 状态 `completed_no_artifact`。
- 根因：提交时 catalog 刷新导致 job 记录的 catalog_fetched_at 与 checkpoint 快照不同；严格身份比较把纯元数据时间戳差异当作冲突，阻断恢复。
- 修复（最小化，scripts/）：`scripts/worker_orchestrator.py` 新增 `_authorization_context_equivalent()`，比较授权快照时忽略 `catalog_fetched_at`；`_execute_translation_attempt()` 的恢复校验中仅对 `authorization_context` 使用该等价比较，其余字段仍严格一致。授权决策字段差异仍拒绝恢复。
- 新增单测：`tests/test_authorization_context_catalog_timestamp.py`（5 条，覆盖等价/不等价/非 dict）。
- 验证：`pytest -q tests/test_authorization_context_catalog_timestamp.py tests/test_vision_model_router_project_shape.py tests/test_slot_wide_reconciliation_issue45.py` → 37 passed。
- 归档失败 run：`data/autonomous_runs/2026-12-04/20261204T215605-806d0f73` → `_archived/`；`data/daily_runs/2026-12-04/research_subscription/20261204T215605-e509efc1` → `data/daily_runs/_archived/research_subscription/`；随后重启 BAT。
- 22:07:14 重启 BAT：`logs/launcher/issue13_research_fix1_20261204T220714.log`（修复 #1 后第 1 次重启）。22:08 已进入 Stage 4（PDF/图片素材处理），Stage 1 重新命中同一 DOI 10.1002/aenm.71878。

### 23:15 — 失败 #2（Stage 6 Reviewer output-retry 签名冲突）与修复 #2
- 进展：该轮翻译 20/20 完成（iceman 为主，104 次自动恢复），Writer 4 槽完成；Translation Reviewer PASS；进入文章级 Reviewer。
- 错误：`RuntimeError: An in-flight Reviewer job belongs to different article inputs; reconcile it before retrying.`
- 证据：`review_report.md.job.json` 对应 job `cli-cd4b7f95e84947bfa73f5a42ac9ec89a`，state=running，input_signature=`ec107a51…`；日志 6883 行 `[Reviewer 闭环] Reviewer 运行异常 (WORKER_OR_MISSING_REPORT)，重写报告，重新审核 (1/2)`，随后 attempt 2 因签名变为 `…:output_retry:1` 而触发冲突。job events.jsonl 在失败时刻仍在写入（step_start/step_finish，23:15:18），stderr.log 0 字节——job 未卡死，只是慢于 reviewer timeout。
- 根因：`worker_orchestrator.py` 的 output-retry 计数被编入 `resume_signature`，重试时签名变化；`run_free_reviewer_worker()` 把同一 run 目录内仍在运行的 job 误判为“不同文章输入”。
- 修复（最小化，scripts/）：新增 `_reviewer_reattach_signature()`；当 active job 处于 `starting/running/outcome_unknown` 且保存了 input_signature 时，改用其自身签名重新附着并继续轮询，不再抛错/重复派发；state=completed 且签名不同仍要求显式 reconcile（保持原安全语义）。
- 单测扩展：`tests/test_authorization_context_catalog_timestamp.py` 新增 4 条 Reviewer reattach 测试；相关定向测试共 **41 passed**。
- 归档失败 run：`20261204T220726-d5c52c8e` → autonomous `_archived/`；`20261204T220726-f8c07948` → daily `_archived/research_subscription/`；重启 BAT。
- 23:18:11 重启 BAT：`logs/launcher/issue13_research_fix2_20261204T231811.log`（修复 #2 后第 2 次重启）。23:18:55 进入 Stage 1/3。

### 23:31 — 失败 #3（Stage 6 Reviewer NameError）与修复 #3
- 错误：`RuntimeError: [REVIEW GATE BLOCKED] reason=MISSING_REPORT path=...\20261204T231824-7f1f75b8\review_report.md`。
- 证据：`review_report.md.job.json` → `state=outcome_unknown`, `error="name 'attempt_output_file' is not defined"`, job_id=`cli-22eec59154f642d98e545ec7fade8261`；该 job 的 events.jsonl 仍在正常写入（读 full_paper_bundle / slot 文件），stderr.log 0 字节。检查上一轮归档的 `20261204T220726-f8c07948/review_report.md.job.json`，同样是 `attempt_output_file` NameError → 失败 #2 的 WORKER_OR_MISSING_REPORT 根因也是它，#2 的签名冲突只是次生症状。
- 根因：`run_free_reviewer_worker()` 中 `_WorkerActivityTracker(... artifact_path=attempt_output_file ...)` 引用了仅在 writer 函数内定义的局部变量；reviewer 的正确产物路径是 `report_file`（同函数 `start_worker(result_path=str(report_file))`）。
- 修复（最小化，scripts/）：第 10959 行左右 `artifact_path=attempt_output_file` → `artifact_path=report_file`（仅 reviewer 分支；writer 分支保持原样）。
- 单测：`tests/test_authorization_context_catalog_timestamp.py` 新增 AST 回归检查（reviewer 函数不得引用 `attempt_output_file`，必须引用 `report_file`）；定向测试 **42 passed**。
- 归档失败 run：`20261204T231824-39cc6130` → autonomous `_archived/`；`20261204T231824-7f1f75b8` → daily `_archived/research_subscription/`；重启 BAT。
- 23:35 左右：上一轮遗留的 reviewer worker supervisor（PID 30092，job cli-22eec…）经检查 events.jsonl 仍在正常写入且已产出完整 review JSON（step_finish reason=stop），未误杀；等待其自然退出后确认无 python 残留，再重启 BAT。
- 重启 BAT：`logs/launcher/issue13_research_fix3_*.log`（修复 #3 后第 3 次重启）。

### 00:02（12-05）— 失败 #4（Stage 6 Reviewer 结果路径占用）与修复 #4
- 错误：`RuntimeError: Reviewer dispatch raised before returning a job_id; inspect the saved local CLI job record before any retry.`
- 证据：`review_report.md.job.json` → `state=outcome_unknown`, `job_id=None`, `error="Completed CLI Job cli-e2f0a6cf4b8b4921b38b595bfae655e5 has a verified result for a different identity, but its output path overlaps this request. The Job-local evidence was preserved; no output was overwritten."`；日志 6522 行显示第 1 轮 Reviewer 返回 FAIL（Slot 1/4），修复后 attempt 2 派发失败。job 目录含 `recovered_result.md` + `recovery_receipt.json`，`state=completed`，`result_path` 指向固定 `review_report.md`。
- 根因：质量修复轮把报告归档为 `review_report.round1.fail.md` 并复用固定 `review_report.md`，但已完成 job 仍占有该输出路径，`opencode_cli_runner._find_active_worker()` 出于防覆盖安全语义拒绝新 job。
- 修复（最小化，scripts/）：`scripts/opencode_cli_runner.py` 新增 `release_completed_job_result_claims()`——仅当已完成 job 的 job-local 证据（receipt + recovered_result.md）哈希与归档报告一致时，把其 `result_path` 指针改到归档副本并写审计文件 `result_path_release.json`；`scripts/worker_orchestrator.py` 在质量 FAIL 归档报告后调用该函数。
- 单测：`tests/test_completed_job_result_path_release.py`（4 条，含 happy path / receipt 哈希不符 / 非 completed job / expected hash 不符）；定向测试共 **46 passed**。
- 归档失败 run：`20261204T233535-fe93b04e` → autonomous `_archived/`；`20261204T233535-5027f2dc` → daily `_archived/research_subscription/`；重启 BAT。
- 00:06:38（12-05）重启 BAT：`logs/launcher/issue13_research_fix4_20261205T000638.log`；Stage 1 命中更新论文 `10.1002/adma.75828`（2026-12-03），需全新翻译。

### 00:36（12-05）— 失败 #4 复现（同类第 2 次）与修复 #4b
- 同一错误：`Reviewer dispatch raised before returning a job_id`；job `cli-4b22955c4fee4b60b1e82be5d34f15e4`，`state=completed`，`result_path` 仍指向固定 `review_report.md`，且无 `result_path_release.json` → 释放逻辑未触发。
- 证据：归档报告 `review_report.round1.fail.md` 2385 bytes / sha `4a7b7c38…`；job-local `recovered_result.md` 2384 bytes / sha `30919fb3…`，receipt 同为 `30919fb3…`。差异为 Windows 文本写入的尾随换行（LF→CRLF，+1 byte），严格 SHA 相等导致释放被跳过。
- 修复 #4b（`scripts/opencode_cli_runner.py`）：`_sha256_ignoring_trailing_whitespace()`；`release_completed_job_result_claims()` 对 expected hash、receipt hash、归档/恢复内容比较同时接受精确 SHA 与去尾随空白 SHA；其余安全条件不变。
- 单测新增 `test_trailing_newline_difference_is_released`；定向测试 **47 passed**。
- 归档失败 run：`20261205T000648-66edb66d`（autonomous，位于 2026-12-05 目录）与 `20261205T000648-219f5908`（daily）→ 对应 `_archived/`；重启 BAT。

### 00:55（12-05）— 草稿创建成功（Objective achieved），仅原生合集待修复
- 00:40:41 重启后的 run（Controller `20261205T004052-86cf821e`，Pipeline `20261205T004052-3fc36894`）在 Stage 6 一次通过 Reviewer（无 quality fail / 无 path 冲突），Stage 7 成功创建草稿：
  - `appmsgid=100001150`，4 篇提交；`delivery_state=DRAFT_CREATED_COLLECTION_PENDING`
  - Stage 8 草稿回读 `verified=true`，4/4 标题匹配（`delivery_result.json.draft_readback_verification`）
  - Worker 调用 17 次，成功 17，0 失败，费用 $0.0000（reviewer/translator/writer 全部 `opencode-go/iceman-contributor-free`）
- 运行最终 EXIT 2 的原因仅是 Stage 7 的原生合集勾选：`NativeCollectionAssignmentError ... slot=1: Locator.wait_for: Timeout 8000ms exceeded`（collection picker 中 `li.select-opt-li` 隐藏）。草稿本身已保存且回读通过。
- 合集修复（collection-only，draft-only，不重跑流水线、不新建草稿）：`python -X utf8 scripts\native_collection_assigner.py --account research_subscription --appmsgid 100001150 assign` → `DRAFT_SELECTION_VERIFIED`，4/4 槽位（SAVED_DRAFT_EDITOR_READBACK，`native_album_membership=PENDING_PUBLICATION`）。与 guoke 早前同类修复一致。
- 旧 `delivery_result.json` 仍记录 `collection_state=NATIVE_ASSIGNMENT_PENDING`（assigner 不改该文件）；权威证据为 assigner 的 `DRAFT_SELECTION_VERIFIED` 输出。
- 结论：research_subscription 草稿已成功生成并回读验证，合集勾选已补齐；未发布、未群发、未改 .env/Cookie/Edge Profile，未动 guoke，未清理 12-03 旧桌面 OpenCode 进程。

### 08:0x（12-05）— 同步上游 9aa3f30 并全新验证 run
- 授权范围：同步 `9aa3f30`、跑定向单测、归档旧 research run、全新启动、观察 Stage 6 nvidia 授权与 Stage 7 原生合集、必要时最小化自愈（同类最多 3 次）、草稿-only。
- 同步：`git fetch https://github.com/Tuzhidingdong/WeChat_bat.git fix/vision-model-selection-local-closure-20261203` → `FETCH_HEAD=9aa3f30`；`git merge --ff-only FETCH_HEAD` 从 `a03c88f` 快进到 `9aa3f30`（`git rev-parse --short HEAD=9aa3f30`）。
- 上游提交 `9aa3f30`：`opencode_model_catalog.is_valid_qualified_model_id()` 接受嵌套命名空间 ID；`build_model_authorization_context()` 与 CLI pre-submission 校验均改用该函数（不再 `count("/")==1`）；`native_collection_assigner.py` 加固 picker；新增 2 组测试。
- 只读复核本地配置（未修改）：`config/opencode_models_policy.json` 与 `config/opencode_models_policy.example.json` 字节一致（sha `e420df831e874641…`）；`paid_fallback_enabled=false`；`config/windows_runtime.json.opencode_cli_path=C:\Users\Administrator\AppData\Roaming\ai.opencode.desktop\cli\2.4.4-x64\opencode-cli.exe`（v2.4.4）。5 个 nvidia 首选 ID + iceman 完整保留。
- 定向单测：`python -m pytest -q tests/test_vision_model_router_project_shape.py tests/test_native_collection_assigner_hardening.py tests/test_authorization_context_catalog_timestamp.py tests/test_completed_job_result_path_release.py -p no:cacheprovider` → **34 passed**。
- 只读路由核对：catalog（fetched_at `2026-12-05T00:11:44+00:00`，587 models）拼接后 5 个首选 nvidia ID 中 4 个存在（`mistral-large-4-1t-a52b` 不在当前目录），`opencode-go/iceman-contributor-free` 存在；ID 拼接 `nvidia/<org>/<model>` 与授权函数新规则一致。
- 归档：已完成 run `20261205T004052-3fc36894`（daily）→ `data/daily_runs/_archived/research_subscription/`；控制器 `20261205T004052-86cf821e`（autonomous）→ `data/autonomous_runs/_archived/`。同名 guoke 控制器 `20261205T010002-ac39c7bf` 属 guoke_lowcarbon，**未触碰**。
- 启动：清除 `OPENCODE_CLI_PATH`/`OPENCODE_AUTH_CLI_PATH`，`WECHAT_DRAFTS_CONFIRM=YES`、`WECHAT_PROVENANCE_GATE_V1=1`，`Run_WeChat_Drafts_Research.bat` → 日志 `logs/launcher/issue15_research_9aa3f30_*.log`。启动前无 python 残留；仅保留 12-03 旧桌面 CLI PID 27780。

### 09:31（12-05）— 失败 #5（同类第 3 次/上限）与修复 #5：释放证据尚未落盘
- 运行 `20261205T081233-741ab816` / `20261205T081233-dc2bbf3a` 在 Stage 6 第 1 轮总编审核 FAIL（定位篇目 1）→ 定向修复 Writer 成功 → 第 2 轮 Reviewer 派发抛 `Reviewer dispatch raised before returning a job_id`，EXIT 2，未创建草稿。
- 关键正向证据：**5 个 nvidia 首选模型全部实际派发且成功**（translator stepfun 9/9、minimax 1/1、mistral 1/1、nemotron-lightning 1/1、nemotron-nano-reasoning 1/1），全程 0 次 `MODEL_NOT_AUTHORIZED_PRE_SUBMISSION`；其余 translator 由 iceman 27 次 + 其他免费 3 次完成，writer/reviewer 全 iceman。总调用 53（成功 51，失败/重调度 2：1 为 tinsel-alpha 空输出、1 为本次 Reviewer 派发），费用 $0.0000。
- 根因（新证据）：job `cli-1dd99e6928ff4f6cae0c971fdf4421e0` state=completed、`final_text_sha256=8fcb663c…`、`result_path` 仍指向固定的 `review_report.md`；归档报告 `review_report.round1.fail.md` 2317 B / sha `2036dc60…`，去尾随换行 sha `8fcb663c…`。**释放函数被调用时（09:28:33），job-local `recovered_result.md` 与 `recovery_receipt.json` 尚未写出（09:31:22/23 才由冲突检测时补写）**，旧逻辑因证据文件缺失直接 `continue`，未释放路径占用。
- 修复 #5（`scripts/opencode_cli_runner.py release_completed_job_result_claims()`）：当 job-local 恢复证据尚未落盘时，回退使用已完成 job 记录自带的 `final_text_sha256`（与归档报告精确或去尾随空白 SHA 一致才释放）；审计新增 `evidence_source` 字段；其余安全条件（state=completed、result_path 精确匹配、不得覆盖证据）不变。
- 单测：`tests/test_completed_job_result_path_release.py` 新增 2 条（记录哈希回退释放 / 无证据且无记录哈希不释放）；定向测试 **36 passed**。
- 失败 run 归档：`20261205T081233-dc2bbf3a` → daily `_archived/research_subscription/`；`20261205T081233-741ab816` → autonomous `_archived/`；重启 BAT。
- 同类错误自主修复次数：2（上轮 #4/#4b）+ 1（本轮 #5）= **3/3，已达上限**，不得再自愈同类问题。

### 09:53（12-05）— 修复 #5 后全新运行成功（Objective achieved）
- 日志：`logs/launcher/issue16_research_fix5_20261205T093418.log`；启动 09:34:18，结束 09:53:03，**EXIT 0**。
- Controller `20261205T093429-e7f19dcf`，Pipeline `20261205T093429-b150ec11`。
- Stage 6 第 1、2 轮总编审核均 FAIL，两次均触发 `[Reviewer 路径释放] 已归档并释放 1 个已完成 Reviewer job 的报告路径占用`，第 2 次修复后第 3 轮审核 PASS；证明修复 #5 的 job 记录哈希回退路径在主流程内真实生效。
- Stage 7 主流程内直接完成原生合集勾选：`collection_state=DRAFT_SELECTION_VERIFIED`，4/4 槽位（文献研究与论文工作流 / 科学机器学习与材料信息学 / 计算化学与原子尺度模拟 / 科研智能体与 AI for Science），`native_album_membership=PENDING_PUBLICATION`，`collection_error=null`，**无需事后补跑 assigner**。
- 新草稿 `appmsgid=100001169`，4 篇；`delivery_state=DRAFT_CREATED_COLLECTION_CONFIGURED`；Stage 8 回读 `verified=true`、4/4 标题匹配，截图 `data\runtime\delivery_screenshots\research_subscription_100001169.png`。
- 本轮 worker：38/38 成功、0 失败/恢复；全部 `opencode-go/iceman-contributor-free`（reviewer 6、translator 26、writer 6），tokens 输入 1,097,042 / 输出 65,311 / 推理 108,292，费用 $0.0000；`publication_performed=false`。本轮 iceman 全程成功故未触发 nvidia 回退。
- 合并两轮证据：首个 9aa3f30 run 中 5 个 nvidia 首选模型全部实际派发并成功、0 次 `MODEL_NOT_AUTHORIZED_PRE_SUBMISSION`；本轮 0 次授权错误。授权层结构性阻断已消除。
- 红线保持：未改 .env/Cookie/Edge Profile，未碰 guoke（其 run `20261205T010002-ac39c7bf` 未触碰），未清理 12-03 旧 CLI PID 27780，未发布/群发。
