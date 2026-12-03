# Windows 一键启动（连接现有 Edge / CDP）

本流程通过双击 BAT 启动完整的微信公众号**草稿**自动化：连接用户已打开、已登录的 Microsoft Edge，复用现有标签页与登录状态，完成环境检查、账号识别、OpenCode Go Worker、内容处理、草稿创建、合集分配与保存后回读验证。

**严格 Draft only：禁止发布、定时发布、群发。**

## 前提条件

1. 安装 Python 3.10+、Playwright 浏览器依赖（`python -m pip install -e ".[browser]"`）及 OpenCode CLI（>= 2.2.5）。
2. 已准备本地配置（gitignored）：`config/accounts.json`、`config/browser.json`、`config/collections.json`、`config/windows_runtime.json`、`config/opencode_models_policy.json` 等。可从 `*.example.json` 复制后按实际账号填写。
3. 在 Microsoft Edge 中打开 `edge://inspect/#remote-debugging`，启用 Remote debugging，并确认显示：`Server running at: 127.0.0.1:9222`（或你配置的端口）。
4. 在该 Edge 中保持两个公众号（`guoke_lowcarbon` / 国科低碳视界、`research_subscription` / 成核生长）已登录的微信公众号页面/标签页可用；`config/browser.json` 中 `selectors.account_name` 必须能唯一识别当前账号，且与 `config/accounts.json` 的 `display_name` 完全一致。
5. `config/browser.json` 需配置正确的 `editor_url`、`save_success_markers`、编辑器与合集选择器。CDP 端点默认 `http://127.0.0.1:9222`，可在本地 gitignored `config/edge_cdp.json` 中覆盖（参考 `config/edge_cdp.example.json`）。

## 初始化（一次性/环境变更后）

```powershell
.\scripts\Initialize_WeChat_Drafts.ps1 -PythonExe "D:\Anaconda\python.exe"
```

- 检测并记录 Python 与 OpenCode CLI 路径/版本到本地 `config/windows_runtime.json`。
- 不创建或修改任何 Windows 计划任务。

## 预检

在仓库根目录运行以下命令进行只读预检（不会启动 Worker 或创建草稿）：

```powershell
.\scripts\Run_WeChat_Drafts.ps1 -Mode preflight -Account all
```

单账号预检时，将 `-Account all` 替换为 `guoke_lowcarbon` 或 `research_subscription`。仓库不提供单独的 `Preflight_WeChat_Drafts.bat`。

预检验证（不启动 Worker、不创建草稿）：
- Python / 本地 runtime 配置
- Edge CDP 端点可用性与到现有 Edge 的连接
- 两个公众号账号在现有 Edge 标签页中的登录状态与身份匹配
- 合集配置与本地素材资产
- 动态 OpenCode Go 模型目录与价格快照/策略
- OpenCode CLI 与受治理的 Worker 路由可用性

报告保存到 `data/autonomous_runs/preflight_last.json`。若 CDP 不可达、找不到正确标签页、账号身份无法确定或存在未保存内容风险等情况，流程会明确报错并停止；不会自动打开扫码登录、不会创建第二个浏览器、不会复制/清理用户 Edge Profile。


## Two account-specific BATs, one shared workflow

For normal local one-account operation, use the corresponding account BAT:

| Local BAT | Account selected | Shared downstream path |
|---|---|---|
| `Run_WeChat_Drafts_Guoke.bat` | `guoke_lowcarbon`（国科低碳视界） | `scripts/Run_WeChat_Drafts.ps1` → `scripts/windows_launcher.py` → `scripts/run_autonomous.py` |
| `Run_WeChat_Drafts_Research.bat` | `research_subscription`（成核生长） | Same shared path; Research additionally supports explicit `--resume-run <run_id>` |

The account BATs only select `-Account`; the shared PowerShell bootstrap loads `config/windows_runtime.json` and calls the same Windows launcher. The launcher performs preflight and applies the Worker-dispatch authorization policy (the BAT default is `WECHAT_DRAFTS_CONFIRM=YES`; `--ask-confirm` / `--confirm` requests an interactive PROMPT), then starts the common Autonomous Controller with the selected `--accounts` scope. The Controller uses the shared `run_controller()` orchestration and invokes `scripts/run_daily_draft.py:run_daily_pipeline(account_name=...)` for each selected account. The account-specific state, run IDs, checkpoints and delivery results are isolated; the core pipeline implementation is shared.

The combined `Run_WeChat_Drafts.bat` passes account scope `all` through the shared Controller and processes both accounts sequentially. For actual concurrent execution in isolated runtime instances, use `Run_WeChat_Drafts_Parallel.bat`; it is a separate opt-in launcher and does not change the single-account or combined BAT behavior.

## 双账号并行运行（你要同时跑两个账号时使用）

双击 **`Run_WeChat_Drafts_Parallel.bat`**。它会先准备两个独立实例，分别执行两个账号的预检；只有两个预检均通过后，才会显示一次统一的 `YES` 确认。确认后两个账号才会并发启动。

- 两个实例分别保存自己的 Controller、Pipeline、Worker Job、checkpoint、日志和报告。
- Edge Profile 保持在原位置，不复制、不清理；两个账号的 Profile 必须是不同且有效的目录。
- 并行运行期间不要同时启动旧版单账号 BAT 或顺序双账号 BAT，以免绕过共享的跨账号去重与资源协调。
- 并行入口默认创建/保存草稿，不会发布、定时发布、提交审核或群发。

## 顺序双账号运行（兼容入口）

双击 **`Run_WeChat_Drafts.bat`**。它沿用旧版共享 Controller，一次处理两个账号，但不是隔离并行模式。

## 单账号一键执行（手动）

双击 `Run_WeChat_Drafts_Guoke.bat` 或 `Run_WeChat_Drafts_Research.bat`，分别只运行指定账号。

执行顺序：
1. 运行预检并显示检查结果与执行计划（账号、Worker 角色、候选模型、费用/策略说明、权限边界）。
2. Worker 启动前执行项目配置的授权门禁：账号 BAT 默认设置 `WECHAT_DRAFTS_CONFIRM=YES`，由操作者既有授权自动确认；需要本次交互确认时，启动 BAT 时加 `--ask-confirm`（或 `--confirm`），这会设置 `PROMPT` 并要求在控制台输入 `YES`，其他输入则取消。注意：默认双击 BAT 并不等同于每次都会再次弹出 YES 提示。
3. 运行完整草稿工作流（按现有架构顺序处理两个账号的草稿创建与合集分配，并进行保存后回读验证）。
4. 输出运行报告与失败恢复信息。

说明：
- 连接复用当前运行的 Edge；自动化结束时仅断开 CDP 连接，不关闭用户 Edge 浏览器与原有标签页。
- 页面存在未保存内容时禁止导航离开并停止。
- 账号身份不明确、标签页不存在/不唯一时 fail closed 并给出唯一需要的用户操作。
- 草稿创建/保存为非幂等操作；出现不确定结果时需按报告与 ledger 对账后再恢复，不会盲目重复创建。
- 不自动安装计划任务、不发布/定时发布/群发、不使用过期模型目录进行 Worker dispatch、不未经授权启动付费模型。

## 日志与失败处理

- 启动器日志：`logs/launcher/`
- 最新错误摘要：`logs/launcher/latest_error.txt`
- 预检报告：`data/autonomous_runs/preflight_last.json`
- 控制器/流水线运行记录：`data/autonomous_runs/`、`data/daily_runs/`（按现有架构）

BAT 在手动模式下结束时会暂停窗口（成功或失败均可看到结果），便于查看错误与恢复指引。

## CDP 连接实现要点（实现说明）

- 统一连接器：`scripts/edge_cdp.py`（端点解析/可用性检查、`connect_over_cdp` 连接、枚举现有 contexts/pages、按账号身份定位唯一标签页、安全断开、未保存内容检查、同账号并发锁）。
- `scripts/browser_control.py` 与 `scripts/native_collection_assigner.py` 及主草稿交付/上传路径复用该连接器，不再在核心流程中各自启动独立 persistent context。
- 断开策略：不关闭用户 contexts/pages；对 CDP `browser` 执行断开并停止 Playwright 客户端，避免关闭用户 Edge 与其他标签页。

## 显式恢复历史 Research run

日常 Research 启动仍使用原有方式，不带参数时继续执行现有的当日恢复发现逻辑。需要恢复指定日期的历史 Research run 时，在 Windows 项目目录中运行：

```powershell
.\Run_WeChat_Drafts_Research.bat --resume-run 20261201T093908-523ab243
```

该参数是 Research Pipeline run ID。入口会按该 ID 查找唯一的 Controller manifest，并要求该 Controller 仅属于 `research_subscription`（「成核生长」）。即使目标 run 位于前一日，也不会被“仅查找当天 run”的自动发现规则跳过。解析成功后仍执行完整的手动 preflight 和既有 Worker 启动确认，再把原始 run ID 传给 `run_autonomous.py --resume-run`。

缺少参数值、同一 run ID 对应多个 manifest、账号不符、目标 run 不存在或目标 run 已完成时，入口明确报错并停止。显式恢复过程中任何错误都不会回退创建新 Controller/run。不带 `--resume-run` 时，原日常 BAT 行为保持不变。

**运行边界：** 代码和 CI 测试不会启动真实 BAT、模型或微信，也不会修改 run/checkpoint/Job。真正恢复前，本地验收必须在历史 Controller manifest 和 Worker Job registry 所在的同一工作树中执行；不能把新 worktree 中缺少旧 registry 误判成历史 Job 不存在。恢复失败时保留原 run，不要用新 run 替代。
