---
name: guanjia-tools
description: 当准备调用管家 MCP 工具时使用，提供 7 个工具（status/dispatch/workflow/wait/result/resume/stop）的调用顺序、关键参数边界与防误用规则。仅做普通本地对话或不使用管家派工时不用。
---

# 管家工具速查

## 1. 查看队列水位
- `guanjia_status`：默认 `brief` 返回 `available` / `idleSlots` / `queuedTasks`；需查看项目近期轮次或工作流状态时传 `detail="full"` + `cwd`。

## 2. 派发单任务与工作流
- `guanjia_dispatch`：派发独立任务（传入 `goal` 与绝对路径 `cwd`，按需附加 `attachments`、`expectedArtifacts`、`acceptance`、`projectContext`、`allowedPaths`、`access`、`readOnly`）。
  - **执行者**：通常省略 `backend` 由统一队列自动分配；网页咨询直连可指定 `deepseek_web` 或 `gemini_web`。
  - **续聊**：传 `continueFrom=<runId>` 时，`cwd` 须与上轮一致且省略 `backend`。
- `guanjia_workflow`：编排有依赖的多任务 DAG（传 `cwd` 与 `plan`，含 `original_request`、`plan_revision`、`tasks:[{id, goal, deps, stage, readOnly?, ...}]` 或 `stages`，可选 `maxParallel`）。
- **工作区隔离与合回**：`readOnly` 默认 `false`。CLI 写任务在独立临时副本中运行，验收通过且无冲突后增量三路合回原 `cwd`（结算后清理副本，运行目录保留 `task.diff`；若发生冲突返回 `E_WORKCOPY_CONFLICT` 及 `conflictDiffFile`）。DAG 下游任务在上游合回后从最新 `cwd` 启动。只读与网页任务直接使用原 `cwd`。

## 3. 后台监控、等待与停止
- **完成监控**：派发回执包含 `completionMonitor`（单任务 `watch_hidden.py`，工作流 `watch_workflow.py`），按 `program` + `args` 挂为后台任务即可在完成时接收通知。
- `guanjia_wait`：限时查询等待（`waitSeconds` 0–25）；返回 `terminal=false` 时继续查询同一 `runId`。
- `guanjia_stop(runId=...)`：请求停止在途任务或尚未执行的 DAG 子任务；提交停止后通过 `guanjia_result(runId=...)` 确认终态。

## 4. 结果查询与工作流续跑
- `guanjia_result(runId)`：获取终态 `reply` / `artifacts` / `accepted`；当 `replyTruncated=true` 时通过 `replyFile` 读取完整回复；失败时依据 `error` / `errorCode` / `acceptance.errors` / `userAction` 排查。
- `guanjia_workflow_resume`：传入 `cwd`（可选 `workflowId`）从既有 `stateDir` 恢复未完成任务。
