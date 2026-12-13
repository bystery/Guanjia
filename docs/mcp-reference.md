# MCP 工具、资源与 Prompt 手册

[← 返回首页](../README.md) · [English](en/mcp-reference.md)

## 8 个公开 MCP 工具

| 工具 | 用途 |
| :--- | :--- |
| `guanjia_panel` | 在默认浏览器打开本机配置面板，并返回 `panelUrl`。 |
| `guanjia_status` | 查看队列余量、真正可派工执行者与 `panelUrl`；`detail` 支持 `brief` / `full` / `diag`。 |
| `guanjia_dispatch` | 派发单任务（CLI 写任务在隔离副本执行，验收通过且无冲突后合回 `cwd`）；支持 `readOnly`、`continueFrom` 续聊与 `sessionHandoff` 接力。 |
| `guanjia_workflow` | 编排带依赖的多任务 DAG（`plan.tasks` 或 `stages`，`maxParallel` 1–16）。 |
| `guanjia_workflow_resume` | 按 `cwd` 或 `workflowId` 恢复未完成的 DAG 工作流。 |
| `guanjia_result` | 按 `runId` 查询终态回复、产物与验收结果；不存在返回 `E_RUN_NOT_FOUND`，冲突时返回 diff 路径。 |
| `guanjia_wait` | 限时查询等待（`waitSeconds` 0–300 秒）；到期只返回 `terminal=false`，不中止后台任务。 |
| `guanjia_stop` | 请求停止在途任务或未启动的 DAG 子任务。 |

## 内置协议能力

- **握手引导（`initialize.instructions`）**：宿主连接时自动注入精简派工与真实代码验收规范，无需手写长篇 System Prompt。
- **标准 `resources`**：
  - `guanjia://guide/strategy`：派工策略与隔离合回原则；
  - `guanjia://guide/tools`：实时同步当前可用执行者与工具用法；
  - `ui://guanjia/model-picker.html`：MCP App 内嵌控制面板。

## 3 套内置 Prompts

| Prompt | 适用场景 | 约束与产出 |
| :--- | :--- | :--- |
| `guanjia_delegate` | 复杂改造与并行交付 | 按管家策略拆解任务、并发派发、跑测核验并合回真实 diff |
| `guanjia_investigate` | 源码调研与根因定位 | 只读分析，要求输出带 `文件:行号` 的真实调用链与证据 |
| `guanjia_review` | 独立只读对抗审查 | 输出 `VERDICT: PASS` 或 `VERDICT: FIX_REQUIRED`（含文件行号与最小复现） |
