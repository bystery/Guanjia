# Guanjia（管家）

面向 Windows 环境的本地多执行者 MCP 任务调度插件（[安全说明](SECURITY.md)）。

将编码、排查与调研任务从主对话异步派发至本机已登录的官方 CLI 或网页 AI 执行者；主对话仅保留 `runId` 与最终交付结果，隔离冗长的中间过程与工具调用上下文。

## 核心特性

- **上下文隔离与异步唤醒**：主对话派发任务后立即获得 `runId` 与后台监控命令（`completionMonitor` / `taskCompletionMonitors`），过程日志留存本地运行目录，终态回复与产物验收结果回传主对话。
- **统一双层调度队列**：在执行者层按模型优先级跨脚手架调度，在账号层按 LRU 轮转；默认全局最大并发 `10`（`≥ 1` 整数可调）、单账号并发 `2`。遇 429 限流自动执行 30–60 秒退避重试，模型或账号连续 3 次不可用自动跳过 12 小时并无缝切换至其他可用路径。
- **写任务隔离与自动合回**：CLI 写任务默认在独立的临时 Git worktree（普通目录为过滤后的临时副本）中执行，保留原仓库的 `HEAD` 与暂存区；通过独立验收且无冲突后自动三路合回原 `cwd` 并回收副本，运行目录保留 `task.diff`。只读与网页任务直接使用原 `cwd`。
- **DAG 多任务编排与断点续跑**：支持通过 `tasks` / `deps` 或分阶段 `stages` 编排依赖工作流，上游验收合回后下游自动从最新工作区启动，并支持从状态目录恢复未完成任务。
- **托管会话与在途控制**：CLI 任务默认启用托管会话（支持 `continueFrom` 续聊及 `guanjia_stop` 请求终止，也可通过 `managedSession: false` 关闭）。
- **独立结果验收与网页对账**：支持文件存在性、内容包含及脚本执行等 `acceptance` 自动验收；网页 AI 通过独立浏览器档案与 CDP 通道绑定会话并核验送达证据。
- **本地可视化控制面板**：提供执行者安装路径探测、账号隔离登录、模型顺序编排、权限模式切换（`full` / `accept-edits`）与队列并发监控。

## 支持的执行者

兼容 Qoder CN、ZCode、Codex、Cursor、Antigravity 等支持标准 stdio MCP 协议的宿主客户端：

- **本地 CLI 执行者**：WorkBuddy、QoderWork CN、Qoder CN、Qoder（国际版）、Codex、Antigravity、ZCode（使用官方客户端与隔离账号档案）
- **网页 AI 执行者**：DeepSeek、Gemini（通过独立浏览器档案与 CDP 调试端口直连）

## 环境要求

- **操作系统**：Windows 10 / 11
- **运行时**：Python 3.12+、Node.js 18+
- **执行环境**：使用对应的 CLI 执行者需安装官方客户端；使用网页 AI 执行者需本机安装 Chrome 或 Edge

## 安装与快速开始

### 1. 配置 MCP 服务

克隆或下载本仓库后，可运行 `python -X utf8 bin/launch_mcp.py --probe` 检查环境与启动路径，再将以下 stdio 配置加入宿主的 MCP 设置（将路径替换为本机实际路径）：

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

也可在仓库根目录安装为命令行包后使用内置入口：

```bash
python -m pip install .
# 安装后可用 guanjia-mcp 启动 MCP 服务，用 guanjia-panel 单独启动控制面板
```

### 2. 登录执行账号

打开本地控制面板 `http://127.0.0.1:18765/`（随 MCP 启动自动监听；也可执行 `python -X utf8 bin/launch_mcp.py --panel` 单独启动），在面板内完成各执行者账号登录即可。安装路径、可用模型目录与执行权限会自动探测，可在面板按需调整模型优先级顺序或将权限模式切换为「允许编辑」（`accept-edits`）。

### 3. 在对话中派发任务

直接向宿主主代理下达编码、排查或调研任务。派工回执返回 `runId` 与后台监控命令，挂后台运行即可在任务完成时自动唤醒主对话。

## 核心工具

| 工具 | 用途 |
| --- | --- |
| `guanjia_status` | 查询统一队列水位、可用槽位与执行者就绪状态（支持 `brief` / `summary` / `full`）。 |
| `guanjia_dispatch` | 派发单任务并立即返回 `runId`；留空 `backend` 由队列自动调度，也可显式指定执行者或 `continueFrom` 续聊。 |
| `guanjia_workflow` | 通过 `plan.tasks`（含 `deps`）或 `stages` 编排多任务 DAG 工作流。 |
| `guanjia_result` | 按 `runId` 查询终态结果、原生回复、产物清单与验收结论；发生合回冲突时返回双方补丁与 `conflict.diff` 路径。 |
| `guanjia_wait` | 限时查询等待同一 `runId`（支持 0–25 秒），包含尚未启动的 DAG 子任务。 |
| `guanjia_workflow_resume` | 从既有工作流 `stateDir` 恢复并续跑未完成的 DAG 任务。 |
| `guanjia_stop` | 向在途托管任务或未启动的 DAG 子任务发送停止请求，终态以执行者回执为准。 |

## 配置与数据存储

- **面板监听**：默认监听 `http://127.0.0.1:18765/`，可通过 `GUANJIA_PICKER_PORT` 指定端口；启动参数加 `--no-panel` 可跳过启动时的面板监听。
- **执行权限**：默认使用 `full` 全自动模式；可在控制面板为指定执行者切换为 `accept-edits`（仅允许编辑工作区文件）。详情见 [安全说明](SECURITY.md)。
- **允许目录**：工作目录校验优先读取数据目录下的 `mcp-allowed-roots.json`（非空路径列表），其次读取环境变量 `GUANJIA_ALLOWED_ROOTS`。
- **本地数据与自动回收**：
  - 数据目录默认为 `~/.guanjia`（可用 `GUANJIA_DATA_DIR` 覆盖），队列、账号池、会话与轮次状态统一持久化在 `guanjia.db`。
  - 运行目录默认为数据目录下的 `runs/`（可用 `GUANJIA_RUNS_ROOT` 覆盖）；临时中间产物在 2 小时后清理，终态记录与会话骨架由内置 GC 按保留窗分批回收，项目源码文件不受影响。
- **Node.js 路径**：默认自动探测，也可在面板手动指定或在环境变量中配置 `GUANJIA_NODE`。

## 常见问题排查

- **面板无法打开**：确认端口 `18765` 未被占用，或设置 `GUANJIA_PICKER_PORT` 后重启服务；若端口已被其他服务占用，MCP 服务本身仍可正常使用。
- **模型不可用**：确认对应执行者客户端已安装且账号已登录，在控制面板刷新模型目录并确认启用状态。
- **工作目录被拒绝**：核对数据目录下的 `mcp-allowed-roots.json` 或环境变量 `GUANJIA_ALLOWED_ROOTS` 是否包含目标项目根目录。
- **任务失败或验收未通过**：优先通过 `guanjia_result` 查看 `error` / `userAction` / `acceptance.errors`，或检查 `~/.guanjia/runs/<runId>/` 下的 `dispatch-runner.log`、`native-turn.json`、`acceptance-diagnostics.json` 及网页任务的 `browser/` 目录。

## 项目结构与本地开发

```text
.mcp.json               标准 MCP 服务声明
.qoder-plugin/          插件清单配置
bin/                    宿主钩子与 MCP 启动入口
hooks/                  宿主生命周期钩子声明
skills/                 任务委托策略与工具使用说明
runtime/guanjia/        核心调度库（butler_lib）、Node.js 驱动（drivers/）与协议桥接（bridges/）
runtime/mcp/            MCP 工具实现与本地控制面板（panel/）
tests/                  单元测试与回归测试
```

安装开发与测试依赖（需要额外进程检查能力时可附带 `process-inspection` 可选依赖）：

```bash
python -m pip install -e ".[dev]"
# 可选：python -m pip install -e ".[process-inspection]"
```

运行测试：

```bash
python -m unittest discover -s tests -v
# 或使用 pytest
pytest
```

## License

MIT，见 [LICENSE](LICENSE)。
