# Guanjia（管家）

面向 Windows 与跨平台桌面开发环境的本地多执行者通用 MCP 调度服务（[安全说明](SECURITY.md)）。

将编码、排查、文档检索与长耗时分析任务异步分发给本机已登录的 CLI 或网页 AI 执行者；主对话通过标准 MCP 协议完成派工、实时事件监控、自动验收与指南读取，无需在各宿主中分别安装私有插件。

## 核心能力

- **统一调度与隔离账号池**：多执行者并发配额与排队、账号额度感知、`NOT_SENT` 自动故障转移，所有原生账号凭据统一隔离存放在本地数据目录中。
- **工作区安全与自动验收**：CLI 写任务默认在隔离工作副本执行，支持 `expectedArtifacts` 与 `acceptance` 多维自动验收，通过且无冲突后合回项目目录；路径校验统一基于真实路径与允许根目录。
- **多任务 DAG 编排**：通过 `guanjia_workflow` 管理带依赖与阶段划分的并发任务图，支持断点续跑（`guanjia_workflow_resume`）与细粒度取消（`guanjia_stop`）。
- **本机控制面板**：内置轻量 Web 面板用于管理账号登录、查询额度、排序模型优先级、调整并发槽位及会话级执行者授权。

## 支持的执行者

- **CLI**：WorkBuddy（国内版 / AI）、QoderWork CN、Qoder CN、Qoder、Codex、Antigravity、ZCode、妙手（CatPaw）
- **网页**：DeepSeek、Gemini（需连接开启远程调试端口的 Chrome / Edge）

## 环境要求与安装

- 运行环境：Python 3.12+、Node.js 18+（网页执行者需本机调试浏览器）。

### 方式一：安装包后直接配置 `guanjia-mcp`（推荐）

在仓库根目录安装：

```bash
python -m pip install .
```

随后在任意支持 stdio MCP 的宿主（Codex / ZCode / Qoder / WorkBuddy / Claude Code / Antigravity 等）中加入：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "guanjia-mcp"
    }
  }
}
```

### 方式二：直接从源码目录启动

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/path/to/guanjia/bin/launch_mcp.py"]
    }
  }
}
```

可通过 `python -X utf8 bin/launch_mcp.py --probe` 检查运行环境、版本与 MCP 指南状态，或运行 `guanjia-panel` 单独打开配置面板。

## MCP 协议能力与防递归隔离

- **内置引导与按需手册**：MCP `initialize` 响应自带精简核心约定（`instructions`），并通过标准 MCP `resources`（`guanjia://guide/strategy`、`guanjia://guide/tools`，按运行态自动同步工具清单与后端状态）和 `prompts`（`guanjia_delegate`、`guanjia_review`）按需提供详细策略与工作流模板。
- **防递归隔离**：由管家拉起的后台 worker 子进程自动携带 `GUANJIA_HOOK_ROLE=worker`；即使子执行者环境连上管家 MCP，服务端也会自动屏蔽 `instructions`、`tools`、`resources` 与 `prompts` 并拒绝调用，防止递归派工。

## 打开配置面板

随时可以通过以下任一方式打开控制面板：

1. 在对话中调用 `guanjia_panel`（自动拉起并在默认浏览器打开）。
2. 直接访问 `http://127.0.0.1:18765/`（MCP 服务运行期间常驻，`guanjia_status` 返回中始终附带 `panelUrl`）。
3. 命令行单独启动：`python -X utf8 bin/launch_mcp.py --panel`。

## MCP 工具（8 个）

| 工具 | 用途 |
| --- | --- |
| `guanjia_panel` | 在默认浏览器打开本机配置面板，并返回 `panelUrl`。 |
| `guanjia_status` | 查看队列余量、真正可派工执行者与 `panelUrl`；`detail` 支持 `brief` / `full` / `diag`。 |
| `guanjia_dispatch` | 派发单任务（CLI 写任务在临时副本执行，验收通过且无冲突后合回 `cwd`）；支持 `continueFrom` 续聊。 |
| `guanjia_workflow` | 编排带依赖的多任务 DAG（`plan.tasks` 或 `stages`）。 |
| `guanjia_result` | 按 `runId` 查询终态回复、产物与验收结果；不存在返回 `E_RUN_NOT_FOUND`。 |
| `guanjia_wait` | 限时查询等待（`waitSeconds` 0–300 秒）；到期只返回 `terminal=false`，不中止后台任务。 |
| `guanjia_workflow_resume` | 从工作流目录恢复未完成的 DAG。 |
| `guanjia_stop` | 请求停止在途任务或未启动的 DAG 子任务。 |

## 常用配置与排查

- **环境变量**：
  - `GUANJIA_DATA_DIR`：数据目录，默认 `~/.guanjia`
  - `GUANJIA_RUNS_ROOT`：运行记录目录，默认 `<GUANJIA_DATA_DIR>/runs`
  - `GUANJIA_PICKER_PORT`：面板端口，默认 `18765`（启动加 `--no-panel` 可禁用监听）
  - `GUANJIA_ALLOWED_ROOTS`：允许的工作区根目录（优先读取 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`）
  - `GUANJIA_NODE`：指定 `node` 可执行文件路径
- **常见问题排查**：
  - **执行者不可用**：调用 `guanjia_panel` 检查可执行路径、账号登录态或网页调试浏览器连接。
  - **工作目录被拒**：将项目根目录加入 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` 后重试。
  - **任务验收失败**：调用 `guanjia_result` 查看 `error`、`acceptance.errors` 与 `runnerLog`。

## 开发与测试

```bash
python -m pip install -e ".[dev]"
pytest
```

## License

MIT，见 [LICENSE](LICENSE)。
