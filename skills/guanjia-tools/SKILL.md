---
name: guanjia-tools
description: 派工、唤醒、收结果。
---

# 管家工具

## 看水位
`guanjia_status`：看 `available`/`idleSlots`，有槽再派。

## 派工
`guanjia_dispatch` / `guanjia_workflow`：给 `goal`、`cwd`、`attachments`。
不传 `model`/`account`/`backend`/`effort`，队列自动分配。
有依赖用 `guanjia_workflow` 的 `plan.tasks[].deps`。

## 挂唤醒
回执带 `completionMonitor`：把 program+args 挂成后台任务（单任务 `watch_hidden.py`，工作流 `watch_workflow.py`）；不挂不唤醒。

## 收结果
`guanjia_result(runId)` 取结果或读失败原因；非终态继续查，别重派。
`ok` 读正文，`failed` 看 `error`；截断按 `replyFile` 回读。
