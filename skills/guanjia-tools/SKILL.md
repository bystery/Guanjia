---
name: guanjia-tools
description: 当准备调用管家 MCP 工具时使用，提供 7 个工具（status/dispatch/workflow/wait/result/resume/stop）的调用顺序、关键参数边界与防误用规则。仅做普通本地对话或不使用管家派工时不用。
---

# 管家工具速查

## 1. 派前看水位
- `guanjia_status`：默认 `brief` 看 `available`/`idleSlots`/`queuedTasks`；需要看项目近期轮次或工作流进度时传 `detail="full"` + `cwd`。

## 2. 派单与工作流
- `guanjia_dispatch`（单任务）：传 `goal`、`cwd`（绝对路径）；按需传 `attachments`（绝对路径）、`expectedArtifacts`、`acceptance`、`projectContext`、`allowedPaths`、`access`（`full` | `accept-edits`）。
  - **禁传项**：不传模型/思考深度/账号参数；通常省略 `backend` 由统一队列自动分配（仅网页直连咨询用 `deepseek_web`/`gemini_web`）。
  - **续聊**：传 `continueFrom=<runId>` 时，`cwd` 须与上轮一致且省略 `backend`。
- `guanjia_workflow`（多任务 DAG）：传 `cwd` 与 `plan`（含 `original_request`、`plan_revision`、`tasks:[{id, goal, deps, stage, ...}]`，可选 `maxParallel`）。
  - **隔离注意**：同一 `cwd` 下 `maxParallel > 1` 会做 worktree/副本隔离；若下游依赖上游产物且共享同目录，需要完整接力请用 `maxParallel=1` 串行。

## 3. 唤醒、等待与停止
- **唯一闹钟**：提交回执带 `completionMonitor`，立刻将 `program` + `args` 挂成后台命令（单任务 `watch_hidden.py`，工作流 `watch_workflow.py`）。
- `guanjia_wait`：限时查询等待（`waitSeconds` 0–25）。返回非终态时继续等同一 `runId`，**不要重派**。
- `guanjia_stop`：请求停止在途 `runId`；`cancel_requested` / `cancel_requested_alive` 仍属非终态，继续用 `guanjia_result` 确认收口。

## 4. 收结果与断点续跑
- `guanjia_result(runId)`：终态取 `reply` / `artifacts` / `accepted`；若 `replyTruncated=true` 按 `replyFile` 回读全文；失败看 `error` / `errorCode` / `acceptance.errors` / `userAction`。
- `guanjia_workflow_resume`：传 `cwd`（可选 `workflowId`）从既有 `stateDir` 续跑未完成任务，避免重复提交整套工作流。
