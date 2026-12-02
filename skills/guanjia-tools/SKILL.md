---
name: guanjia-tools
description: 当准备调用管家 MCP 工具时使用，提供 7 个工具（status/dispatch/workflow/wait/result/resume/stop）的调用顺序、关键参数边界与防误用规则。仅做普通本地对话或不使用管家派工时不用。
---

# 管家工具速查

## 1. 派前看水位
- `guanjia_status`：默认 `brief` 看 `available`/`idleSlots`/`queuedTasks`；需要看项目近期轮次或工作流进度时传 `detail="full"` + `cwd`。

## 2. 派单与工作流
- `guanjia_dispatch` 是默认派工方式。每次提交一个任务，多个互不依赖的任务分别派发。传 `goal` 和绝对路径 `cwd`，按需传 `attachments`、`expectedArtifacts`、`acceptance`、`projectContext`、`allowedPaths`、`access`、`readOnly`。
  - **执行者**：通常省略 `backend` 由统一队列自动分配（仅网页直连咨询用 `deepseek_web`/`gemini_web`）。
  - **续聊**：传 `continueFrom=<runId>` 时，`cwd` 须与上轮一致且省略 `backend`。
- `guanjia_workflow`（多任务 DAG）：需要自动处理任务依赖时使用。传 `cwd` 与 `plan`（含 `original_request`、`plan_revision`、`tasks:[{id, goal, deps, stage, readOnly?, ...}]`，可选 `maxParallel`）。
- `readOnly` 默认 `false`。两种入口的 CLI 写任务都从当前 `cwd` 建立独立临时副本。自身自动验收通过且无冲突时，增量自动三路合回原 `cwd`。只读和网页直连任务使用原 `cwd`。
- DAG 子任务在所有上游通过后启动，可读到上游已合回的改动。需要独立审查时，向原 `cwd` 派发普通 `readOnly=true` 任务。

## 3. 唤醒、等待与停止
- **独立闹钟**：每次提交回执带 `completionMonitor`，立刻将对应的 `program` + `args` 挂成后台命令（单任务 `watch_hidden.py`，工作流 `watch_workflow.py`）。多次 `dispatch` 分别挂载，谁先完成就先收谁的结果，不等其他任务。
- `guanjia_wait`：限时查询等待（`waitSeconds` 0–25）。返回非终态时继续等同一 `runId`，**不要重派**。
- `guanjia_stop(runId=...)`：也可停止尚未执行的 DAG 子任务。取消请求仍属非终态，继续用 `guanjia_result(runId=...)` 确认；同一入口也可查询被阻断的子任务。
- 写任务结算后立即清理副本，在运行目录保留 `task.diff`。如返回 `E_WORKCOPY_CONFLICT`，查看回执 `workspace` 内的双方 diff 和 `conflictDiffFile`，由主对话处理冲突。

## 4. 收结果与断点续跑
- `guanjia_result(runId)`：终态取 `reply` / `artifacts` / `accepted`；若 `replyTruncated=true` 按 `replyFile` 回读全文；失败看 `error` / `errorCode` / `acceptance.errors` / `userAction`。
- `guanjia_workflow_resume`：传 `cwd`（可选 `workflowId`）从既有 `stateDir` 续跑未完成任务，避免重复提交整套工作流。
