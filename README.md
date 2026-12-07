# Guanjia（管家）

面向 Windows 的本地多执行者 MCP 任务调度插件（[安全说明](SECURITY.md)）。

将编码、排查与调研任务从主对话异步派发至本机已登录的 CLI 或网页 AI 执行者；主对话仅保留 `runId` 与最终交付结果，隔离冗长过程上下文。

## 核心特性

- **上下文隔离与异步唤醒**：派发任务后立即返回 `runId` 与后台监控命令，执行过程留存本地，终态回复与产物验收结果按完成顺序回传主对话。
- **双层队列与自动容错**：跨执行者按模型优先级与账号可用状态调度并发，遇限流或不可用时自动退避并切换可用执行者。
- **工作区隔离与自动合回**：CLI 写任务默认在独立临时副本中执行，通过独立验收且无冲突后自动合回原工作区并清理副本；只读与网页任务直接读取原目录。
- **DAG 工作流与断点续跑**：支持通过 `tasks` / `deps` 或 `stages` 编排依赖工作流，支持 `continueFrom` 续聊、`guanjia_stop` 终止及工作流恢复。
- **本地控制面板**：统一提供安装探测、账号隔离登录、模型优先级编排、权限模式切换（`full` / `accept-edits`）与并发配置。

## 支持的执行者

兼容 Qoder CN、ZCode、Codex、Cursor、Antigravity 等支持标准 stdio MCP 协议的宿主客户端：

- **本地 CLI 执行者**：WorkBuddy（国内版 / AI）、QoderWork CN、Qoder CN、Qoder（国际版）、Codex、Antigravity、ZCode、妙手（CatPaw）
- **网页 AI 执行者**：DeepSeek、Gemini（通过独立 Chrome / Edge 浏览器档案连接）

## 环境要求

- Windows 10 / 11、Python 3.12+、Node.js 18+
- CLI 执行者需安装对应官方客户端；网页 AI 执行者需安装 Chrome 或 Edge

## 安装与快速开始

### 1. 配置 MCP 服务

克隆或下载仓库后，可运行 `python -X utf8 bin/launch_mcp.py --probe` 检查环境，再将以下 stdio 配置加入宿主 MCP 设置：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/plugins/guanjia/bin/launch_mcp.py"]
    }
  }
}
```

也可在仓库根目录执行 `python -m pip install .`，之后直接使用 `guanjia-mcp` 启动 MCP 服务、`guanjia-panel` 启动面板。

### 2. 登录与配置执行者

打开本地控制面板 `http://127.0.0.1:18765/`（随 MCP 自动监听，也可通过 `--panel` 单独启动），完成各执行者账号登录，并按需调整模型优先级或切换权限模式为「允许编辑」（`accept-edits`）。

### 3. 派发任务

在宿主对话中直接下达编码、排查或调研任务，主代理通过以下 7 个公开 MCP 工具完成派发、监控与结果回收：

| 工具 | 用途 |
| --- | --- |
| `guanjia_status` | 查询统一队列水位、可用槽位与执行者就绪状态（支持 `brief` / `summary` / `full`）。 |
| `guanjia_dispatch` | 派发单任务并立即返回 `runId`；留空 `backend` 由队列自动调度，也可显式指定执行者或 `continueFrom` 续聊。 |
| `guanjia_workflow` | 通过 `plan.tasks`（含 `deps`）或 `stages` 编排多任务 DAG 工作流。 |
| `guanjia_result` | 按 `runId` 查询终态结果、原生回复、产物清单与验收结论；发生合回冲突时返回 `conflictDiffFile`。 |
| `guanjia_wait` | 限时查询等待同一 `runId`（支持 0–25 秒），覆盖在途单任务与未启动的 DAG 子任务。 |
| `guanjia_workflow_resume` | 从既有工作流 `stateDir` 恢复并续跑未完成的 DAG 任务。 |
| `guanjia_stop` | 向在途托管任务或未启动的 DAG 子任务发送停止请求，终态以执行者回执为准。 |

## 常用配置与排查

- **常用环境变量**：`GUANJIA_DATA_DIR`（默认 `~/.guanjia`）、`GUANJIA_RUNS_ROOT`（运行目录，支持自动回收）、`GUANJIA_PICKER_PORT`（默认 `18765`；启动加 `--no-panel` 可禁用监听）、`GUANJIA_NODE`、`GUANJIA_ALLOWED_ROOTS`（优先读取数据目录下的 `mcp-allowed-roots.json`）。
- **常见排查**：
  - **模型或执行者不可用**：确认官方客户端已安装、账号已登录，并在面板刷新模型目录。
  - **工作目录被拒绝**：检查 `mcp-allowed-roots.json` 或 `GUANJIA_ALLOWED_ROOTS` 是否包含目标项目根目录。
  - **任务失败或未通过验收**：优先通过 `guanjia_result` 查看 `error`、`userAction` 与 `acceptance.errors`，必要时核对运行目录下的日志。

## 本地开发与测试

```bash
python -m pip install -e ".[dev]"   # 可选进程检查额外依赖：.[process-inspection]
pytest
```

核心目录：`bin/`（宿主钩子与 MCP 启动入口）、`hooks/`、`skills/`、`runtime/guanjia/`（调度库与驱动）、`runtime/mcp/`（MCP 服务与面板）、`tests/`。

## License

MIT，见 [LICENSE](LICENSE)。
