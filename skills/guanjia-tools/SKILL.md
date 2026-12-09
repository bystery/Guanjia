---
name: guanjia-tools
description: 当准备调用管家 MCP 工具时使用，提供 8 个工具（panel/status/dispatch/workflow/wait/result/resume/stop）的调用顺序、关键参数边界与防误用规则。仅做普通本地对话或不使用管家派工时不用。
---

# 管家工具速查

## 1. 打开配置面板与查看队列
- `guanjia_panel`：用户需要登录账号、查额度、改模型优先级、切换全局启停或调并发时调用，自动在浏览器打开面板并返回 `panelUrl`。
- `guanjia_status`：默认 `brief` 返回 `available`、`idleSlots`、`queuedTasks`、`dispatchableBackends`、`blockedBackends`、`dataDir`、`panelUrl`。需要就绪原因与近期派工时传 `detail="full"` + `cwd`；需要完整账号明细与内部诊断时传 `detail="diag"`。

## 2. 派发单任务与工作流
- `guanjia_dispatch`：派发独立任务（必传 `goal`，按需传 `cwd`、`attachments`、`expectedArtifacts`、`acceptance`、`projectContext`、`allowedPaths`、`access`、`readOnly`）。
  - **执行者**：通常省略 `backend` 由统一队列分配；网页直连可指定 `deepseek_web` 或 `gemini_web`（仅在 `dispatchableBackends` 中出现时立即可用）。
  - **验收字段**：`expectedArtifacts` 项为 `{"path": "...", "contains"?: "..."}`；`acceptance` 项支持 `file_contains`（`path`, `value`）、`file_not_empty`（`path`）、`reply_non_empty`、`reply_contains`（`value`）、`script`（`cmd`: 字符串数组）。
  - **续聊**：传 `continueFrom=<runId>` 时，`cwd` 须与上轮一致且省略 `backend`。
- `guanjia_workflow`：编排有依赖的多任务 DAG（传 `cwd` 与 `plan`，含 `original_request`、`plan_revision`、`tasks:[{id, goal, deps, stage, readOnly?, ...}]` 或 `stages`，可选 `maxParallel`）。
- **工作区隔离与合回**：`readOnly` 默认 `false`。CLI 写任务在独立临时副本中运行，验收通过且无冲突后合回原 `cwd`；只读与网页任务直接读取原 `cwd`。

## 3. 后台监控、等待与停止
- **完成监控**：派发回执包含 `completionMonitor`（单任务 `watch_hidden.py`，工作流 `watch_workflow.py`），按 `program` + `args` 挂为后台任务即可在完成时接收通知。
- `guanjia_wait`：限时查询等待（`waitSeconds` 0–300，默认 0）。超时仅返回 `terminal=false`，**绝不会中止后台任务**。
- `guanjia_stop(runId=...)`：请求停止在途任务或尚未执行的 DAG 子任务；提交停止后通过 `guanjia_result(runId=...)` 确认终态。

## 4. 结果查询与工作流续跑
- `guanjia_result(runId)`：获取终态 `reply` / `artifacts` / `accepted`；`runId` 不存在直接返回 `E_RUN_NOT_FOUND`（勿重试），正在跑但未落回执返回 `observation_unknown` / `running`。`replyTruncated=true` 时读 `replyFile`。
- `guanjia_workflow_resume`：传入 `cwd`（可选 `workflowId`）从既有 `stateDir` 恢复未完成任务。
