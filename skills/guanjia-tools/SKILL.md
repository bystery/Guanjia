---
name: guanjia-tools
description: 在使用管家 MCP 派工、编排工作流、查询结果、续聊、恢复、停止或调整执行者设置时使用。可独立调用。
---

# 管家工具

调用前查看当前 MCP 工具参数契约。

## 派工与工作流

- **先看水位再派工**：`guanjia_status`（缺省即队列水位）确认 `available`、`maxConcurrency`、`queueLength`、`idleSlots`、`coolingAccounts`；`available:false` 时按 `reason` 的唯一动作处理（通常是打开面板完成账号登录），不要盲目连派。
- **派发不选执行者**：`guanjia_dispatch` / `guanjia_workflow` 直接派发，**不传 `model`/`effort`/`account`/`backend`**——执行者、模型、账号由统一队列自动分配并交错轮转；显式传 CLI 执行者名会被拒（`E_BACKEND_QUEUE_HINT`）。唯一例外：网页咨询显式传 `backend="deepseek_web"` 或 `"gemini_web"` 直连。
- **配置入口在面板**：账号、模型、并发上限（MAX）、防风控等全部在 README 面板（http://127.0.0.1:18765/）配置，主对话不代做账号/模型选择。
- **独立任务**：用 `guanjia_dispatch`，提供清楚的 `goal` 和已授权的 `cwd`。多项互不干扰的任务可并行调用（队列按并发上限自动排队）。
- **附件纪律（硬规则）**：除一眼可答的简单问答外，派工必须把相关文件（源码、报告、数据）以绝对路径传 `attachments`——只写 goal 文字，执行者看不到本地文件内容。goal 里引用了文件路径却零附件时回执会带 warning：补附件重派，不要裸派。
- **并行与工作副本**：需要并行时显式填写 `plan.maxParallel`（1–16）。**同阶段共享目录的修改任务会自动隔离到独立工作副本（`workcopies`），避免互相覆盖。**
- **网页咨询与附件**：网页执行者（DeepSeek/Gemini）需显式 `backend="deepseek_web"|"gemini_web"`，`attachments` 仅限已授权材料的绝对路径。给网页执行者发材料**一律用模型可读格式**（.txt/.md/.pdf 等；代码/报告先合并成纯文本，用 `===== 路径 =====` 分隔符拼接，单文件 ≤250KB、≤10 个）；zip/压缩包能上传但模型读不到内容（只见文件名），仅当"文件本身就是交付物"时才传。文本类材料原生上传失败时插件会自动回退为正文内联（≤96KB/8 文件），无需手工改写。
- **工作流编排**：有依赖的计划用 `guanjia_workflow`，在 `plan.tasks` 中用 `deps` 表达依赖；`tasks` 节点同样无需 backend/model。

## 账号与队列水位

- **账号全部交给队列**：派工不传 `account`，队列按（账号 × 单账号并发副本）交错轮转出槽，多账号并行派工不需要也不应该指定账号；账号的启用/停用/登录在面板配置。
- **零可用账号在提交时明确拒单**（`E_QUEUE_ZERO_ACCOUNTS`）：按 detail 打开面板完成账号登录后重派，不要连派试探。续聊钉住的原账号冷却/停用会明确拒绝（`E_CONTINUE_ACCOUNT_COOLDOWN` / `E_CONTINUE_ACCOUNT_DISABLED`，含冷却原因与预计恢复时刻）：新开非续聊任务由队列分配可用账号。
- **在飞水位看 `guanjia_status`**：`busySlots`/`idleSlots`/`queuedTasks` 直接可读；逐 run 账号/ageMinutes 的在飞视图用 `detail="full"`。**禁止心算**自己派了几路。
- **派工回执**：回执回显 `taskId` 与 `queue.queued`。账号在队列出槽时才分配：回执的 `account`/`backend` 可能延迟（`accountSelection:"pending"`），**不代表没派出去**——按回执的 `runId` 正常挂监视器、查结果，不要重派。

## 派工前自检清单

1. `cwd` 必须真实存在且在授权范围内（不存在 → `E_CWD_MISSING`）。
2. 网页执行者材料一律模型可读格式——按上方"网页咨询与附件"节处理，勿重复整理。
3. 队列无可用账号（`E_QUEUE_ZERO_ACCOUNTS`）或续聊账号冷却：按 detail 的唯一动作处理（打开面板登录 / 等恢复 / 新开非续聊任务），不要连派试探。
4. `runId` 只从回执复制（压缩摘要里的 ID 不可信，错了会 `E_RUN_NOT_FOUND` 或误认他人 run）。
5. `waitSeconds` ≤25（语义是查询等待不是任务期限，宿主工具 30s 超时——传 45 必超时）。

## 完成提醒（每次派工后必做）

- **派工回执到手后，第一动作（硬规则——不挂监视器就没有任何机制唤醒会话）**：回执带 `completionMonitor` 时，任何其他工具调用/长输出之前，立即用一条后台命令（`runInBackground`）把它挂成宿主后台任务（Qoder 用 Monitor，ZCode 等用后台 shell）：
  - 命令 = `completionMonitor.program` + 每个 `completionMonitor.args` 逐个引号拼接，原样照抄回执，不要自己重拼路径；`pythonw.exe` 可换同目录 `python.exe`（等价，日志更友好）。
- **工作流**：`guanjia_workflow` 回执同理，立即挂 `<插件runtime>/python/pythonw.exe -X utf8 <插件runtime>/mcp/watch_workflow.py <stateDir>`（`stateDir` 取自回执）。
- 监视器在终态输出一行事件（单任务 `guanjia.completed`，工作流 `guanjia.workflow.completed`）并**自动退出** → 后台任务完成通知唤醒主会话；1200 秒无动静会先发 `guanjia.watchdog` 兜底唤醒，超时仍未被唤醒时主动 `guanjia_result(runId)` 轮询一次。收到 `guanjia.watchdog` / `guanjia.stalled` 只是失联提醒**不是失败**——先 `guanjia_events` / `guanjia_observe_lost` 核对进程与产物，绝不盲目重派。
- **turn 中断恢复**：发现本轮派工后对话曾中断/报错，或 result 显示非终态且未见监视器时：
  1. 先补挂再继续等：回执的 `completionMonitor` 重新挂成后台任务，并调 `guanjia_monitor(action=confirm)` 补确认。
  2. 补挂报 `E_MONITOR_NOT_FOUND` 时按 result 的重试指引处理，不要凭空重派。
- **被唤醒后**：用原 `ownerSessionId` 调 `guanjia_result(runId)` 读结果（工作流读 `workflow-summary.json` 或 `guanjia_status(cwd=stateDir)`）→ 独立验收；管理型结果读到终态时已自动签收，可直接继续验收/收口，无需再调 `guanjia_ack`（非管理型如网页执行者仍用 `guanjia_ack(runId)` 确认）；若事件带 `partial:true` / `source:"receipt"`（只是合法终态回执，验收/chain 可能尚未落盘），先读 result，显示 `awaiting_acceptance` 就继续等待/查询，不重派。
- 兜底：监视器丢失时，用户每条发言的 hook 会注入待验收轮次，`guanjia_events` 也可随时找回（缺省优先返回待处理，历史日志只回少量；要完整历史传 `detail="full"`）；若宿主确实不支持后台任务，则只能轮询/等下次发言，必须如实说明不能主动唤醒。

## 查询、恢复与停止

- **查询结果**：用 `runId` 调用 `guanjia_result` 或 `guanjia_wait`。**`ownerSessionId` 可省略**（查询/停止/确认按 runId 能力访问）；只有派工 `guanjia_dispatch` 传本轮 hook 注入的 owner。默认 `summary` 回完整回复；多路收结果用 `detail="compact"`，预览默认 4000 字，被截断时按 `replyFile` 回读全文（`replyTruncated`/`replyOmittedChars` 说明省略量）。
- **回复来源**：`partialReply:true` 表示终态缺正文、回复取自过程中累计的流式文本；`replySource` 为 `result`/`stream`/`none`。unknown/无回执时先按回执与 `replyFile` 核对已有产物，**勿整单重派**。
- **wait 是查询等待，不是任务期限**：`waitSeconds` 0–25（默认 15）；超时返回 `terminal:false`，继续查同一 runId，不要重派。
- **found 语义**：`found:false` 只代表 run 不存在（`E_RUN_NOT_FOUND`）；`found:true` + `running/queued/observation_unknown` 代表 run 存在但尚无终态，继续查，**绝不重派**。
- **状态机与下一步**：
  | 返回状态 | 下一步 |
  | --- | --- |
  | `running` / `observation_unknown` | 结果未落盘或观察未确认终态：继续查询同一 `runId`，**绝不盲目重派**。 |
  | `queued` | 正常等待态：任务在统一队列排队等槽位（或已出槽尚未开始执行）。继续查询同一 `runId`，**绝不重派**——重派会制造重复任务并多占一个队列名额。 |
  | `cancel_requested` | 停止请求已提交、仍在 15 秒宽限内：继续查询同一 `runId`，不要重派。 |
  | `cancel_requested_alive` | 停止请求已过宽限，但进程仍存活或无法探活：这是非终态，插件不会强杀或伪造取消；继续核对进程/产物，不要重派。 |
  | `observed_lost` | 进程失联：检查产物或走恢复观察流程。 |
  | `awaiting_acceptance` | 读取产物与检查证据，按验收要求处理。 |
  | `ok` / `failed` / `cancelled` | 终态：管理型结果读 `guanjia_result` 时已自动签收，可直接验收收口；非管理型（网页执行者）用 `guanjia_ack` 确认收到。 |
- **找回与中止**：`guanjia_events` 按 cwd 找回最近 run 与待处理（owner 跨轮变化不影响找回）；缺省优先返回待处理（待确认通知/监视提醒），历史日志只回少量，显式 `limit` 同时限制历史行与历史 ID，`detail="full"` 才取全量；`cwd` 可省略——`guanjia_status`/`guanjia_events` 此时以管家数据根为范围（回执 `cwd:null`）。工作流用 `guanjia_workflow_resume` 恢复。`guanjia_stop` 支持 `waitSeconds`（默认 10，0–25）：同一调用内等收口，能直接拿到终态；仍可能得 `cancel_requested`（宽限内），继续查同一 runId 即可。`guanjia_stop` 后若执行进程已退出但未写回执，15s 宽限后下一次 result/status 会自动按 `E_CANCEL_UNCONFIRMED` 取消定态收口（**不强杀**）。进程仍存活时不会伪造终态，只会显示 `cancel_requested_alive`。
- **实时纠偏**：`guanjia_steer` 用 `instruction` 或 `goal`（任一非空即可；两者同时给且不同 → `E_BAD_INSTRUCTION`），把纠偏写进执行者下一轮输入，不重派。
- **常见拒绝的下一步**：
  | 错误 | 下一步 |
  | --- | --- |
  | `E_BACKEND_QUEUE_HINT` | 派工传了执行者/账号/备用执行者：删除这些参数重派——留空 `backend` 由统一队列自动分配（仅网页咨询显式传 `deepseek_web` / `gemini_web`）。 |
  | `E_QUEUE_ZERO_ACCOUNTS` | 统一队列无可用账号：打开 README 面板完成账号登录/启用后重派，不要连派试探。 |
  | `E_CONTINUE_ACCOUNT_COOLDOWN` / `E_CONTINUE_ACCOUNT_DISABLED` | 续聊钉住的原账号冷却中/已停用：按 detail 的预计恢复时刻等待，或新开**非续聊**任务由队列分配可用账号。 |
  | `E_BACKEND_UNAVAILABLE` | 按 detail 的 userAction 启动调试浏览器/登录/安装后重试；不要连发。 |
  | `E_REPLY_ONLY_EXECUTOR` | detail 会列出违规字段：网页执行者只收 goal/cwd/attachments + `reply_*` 验收；删除 `access/expectedArtifacts/expectedReply/managedSession`。`projectContext` 会自动并入 goal。 |
  | `E_MANAGED_RUN_NOT_RESUMABLE` | 该轮无已确认终态，不能 `continueFrom`；先 `guanjia_result`，若进程已消失按产物/mtime 评估后全新派工。 |
  | `E_ATTACHMENT_DROPPED/REJECTED` | 文本类材料会自动改走正文内联重试；zip/二进制若站点未出附件卡，检查页面后重试一次，不要重复上传——要模型读的材料先按附件纪律转纯文本，zip 仅当文件本身是交付物时才传。 |