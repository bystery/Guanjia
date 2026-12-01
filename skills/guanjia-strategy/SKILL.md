---
name: guanjia-strategy
description: 委派、唤醒、验收。
---

# 管家策略

## 委派
1. 目标明确后立即派实质工作。
2. 调研、读码、改文件交给执行者；主对话留上下文决策。
3. 互不干扰的并行派；有依赖时错开。

## 派工约束
4. 派前用 `guanjia_status` 看 `available`/`idleSlots`。
5. `guanjia_dispatch` / `guanjia_workflow` 不指定模型或账号。

## 唤醒与收口
6. 派工后把 `completionMonitor`（工作流 `watch_workflow.py <stateDir>`）挂成后台任务——唯一闹钟。
7. 被唤醒后用 `guanjia_result(runId)` 收结果或读失败原因；非终态继续查，别重派。
8. 按需核对产物，达标即收口；只给结论与证据。
