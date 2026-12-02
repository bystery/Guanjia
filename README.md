# Guanjia（管家）v1.1 — 本地多执行者派工调度插件

[安全说明](SECURITY.md)

把编码、排查、调研类任务从主对话派发给本机已登录的官方 CLI 脚手架或网页 AI；
主对话只见 `runId` 与最终结果，不背中间过程的上下文。

## 这是什么

一个面向 Windows 本地多执行者的通用 MCP 调度插件（兼容 Qoder CN / ZCode / Codex /
Cursor / Antigravity 等支持 stdio MCP 的宿主）。主代理通过 `guanjia_dispatch`（单任务）
或 `guanjia_workflow`（DAG 多任务编排）把任务交给统一队列；执行者、模型、账号
由队列自动分配（也支持在需要时显式指定执行者）。插件负责账号轮转、在途纠偏与终止、
结果验收与完成唤醒。

支持的执行者：

- CLI 脚手架：WorkBuddy、QoderWork CN、Qoder CN、Qoder（国际版）、Codex、
  Antigravity、ZCode（官方客户端 + 本地登录凭据）
- 网页 AI：DeepSeek、Gemini（CDP 驱动独立浏览器档案）

## 重要：这是本地高权限自动化工具

- **默认使用 `full` 全自动执行权限。** 任务以本机已登录账号身份读写项目和运行命令。
  如需限制权限，在面板选中对应执行者，将执行权限切换为「允许编辑」(`accept-edits`)。
- `guanjia_dispatch` 和 `guanjia_workflow` 的 `readOnly` 默认 `false`。CLI 写任务使用独立的临时 Git worktree，普通目录使用过滤后的临时副本。只读与网页直连任务直接使用原 `cwd`。
- 写任务基于启动时的实际文件视图执行，自动验收通过且无冲突时，增量三路合回原 `cwd`，保留用户的 HEAD 和暂存区。副本结算后立即回收。冲突返回 `E_WORKCOPY_CONFLICT` 并保存两侧 diff 和 `conflict.diff`，由主对话处理。运行目录保留 `task.diff`。
- DAG 下游任务在上游验收并合回后启动，从最新的原 `cwd` 读取所有上游文件改动。独立任务分别派工，存在前后依赖时使用工作流。
  执行者仍拥有当前用户权限，详情见 [安全说明](SECURITY.md)。

## 环境要求

- **仅支持 Windows 10/11**。源码运行需要 Python 3.12+ 和 Node.js 18+。
- 想用哪个 CLI 执行者，就装好并登录哪个官方客户端；网页执行者需要本机 Chrome 或 Edge。

## 安装与快速开始

1. 克隆或下载本仓库源码，按宿主的 MCP 设置配置下方启动命令。
2. 打开管家面板 `http://127.0.0.1:18765/`（对话激活插件即可打开；也可在
   仓库根目录执行 `python -X utf8 bin/launch_mcp.py --panel` 脱机启动，端口可用
   `GUANJIA_PICKER_PORT` 覆盖），登录各脚手架账号即可；安装路径、允许目录、默认模型与执行者放行均会自动就绪，模型顺序可在面板按需调整。
3. 对话里直接交办任务；派发回执带完成监视命令，挂后台即可在完成时唤醒主对话。
4. 配好后无需再选模型/脚手架/账号；`deepseek_web` / `gemini_web` 为网页咨询直连旁路。

> 注：在 Windows 上使用 `Qoder CLI CN 1.1.26` 和 `1.1.75-hotfix.1`，通过 `--plugin-dir` 加载临时 `PostToolUse` Hook，并接入本地 stdio MCP 探针。`1.1.26` 的 MCP 已完成 `initialize` 和 `tools/list`。临时 CLI 配置没有完整登录态，会话未进入工具执行阶段，未观察到 `tools/call` 和 Hook 退出事件。MCP matcher 与 `asyncRewake` 唤醒仍待实测，当前沿用回执中的 `completionMonitor` 和 `taskCompletionMonitors`。

### 其他标准 MCP 宿主

下载或克隆本仓库。运行 `python -X utf8 bin/launch_mcp.py --probe` 查看启动路径，
再将以下 stdio 配置加入宿主的 MCP 设置，将 `C:/plugins/guanjia` 换成本机路径。
该配置使用通用 MCP 启动命令，适用于支持 stdio 的客户端。

~~~json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/plugins/guanjia/bin/launch_mcp.py"]
    }
  }
}
~~~

也可以运行 `python -m pip install .` 后用 `guanjia-mcp` 作为 stdio 命令，
用 `guanjia-panel` 单独启动面板。

## 面板与并发配置

- 默认地址为 `http://127.0.0.1:18765/`。可通过 `GUANJIA_PICKER_PORT` 覆盖。
- 端口被其他服务占用时，MCP 会输出提示并继续服务。加 `--no-panel` 可跳过启动时的面板监听。
- 全局最大并发 MAX：**≥1 的整数、无上限**，默认 10；单账号并发 X 默认 2。
- 新架构无防风控开关、无入队探针。

## 新架构：统一双层队列

- 双层调度：**跨脚手架优先 + 账号 LRU**。先按已配模型顺序判定可用性、跨脚手架挑
  可用执行者，再在账号层按 LRU 轮转出槽；模型不可用自动切下一个，全部已配模型
  均不可用才换账号或脚手架转派。
- 并发：MAX（全局）× X（单账号）控制同时执行的任务数，其余排队等槽位。
- 429 短喘息：遇 429/限流只做 30~60s 的短暂停顿再重试，不做长冷却。
- 失败跳过：模型/账号累计 3 次失败后跳过 12h，期间由其他模型/账号接手。
- 上下文隔离：主对话只见 `runId` 与最终结果，中间过程不进入主对话上下文。
- 结果验收：支持产物/回复内容 `acceptance`；网页"配额提示当任务产出"的假完成会
  标 `deliveryUncertain`，不当成功验收。
- 本地数据：运行记录在数据目录的 `runs/`；可弃临时产物
  2 小时后清理，回执/会话骨架一天后由内置 GC 分批回收；执行者写出的项目文件不受影响。

## 7 个核心工具

| 工具 | 用途 |
| --- | --- |
| `guanjia_status` | 查统一队列水位与可用性（available/maxConcurrency/idleSlots/queuedTasks/directWebBackends/reason）。 |
| `guanjia_dispatch` | 派发单任务，立即返回 `runId`；留空 `backend` 由队列自动分配，也可显式指定执行者。 |
| `guanjia_workflow` | 用 `plan.tasks` + `deps` 编排有依赖的多任务（不强求填写产物声明）。 |
| `guanjia_result` | 按 `runId` 查状态、原生回复与验收结果。 |
| `guanjia_wait` | 对同一 `runId` 做一次限时查询等待（0–25s），未到终态继续查、不重派。 |
| `guanjia_workflow_resume` | 从既有工作流 stateDir 续跑未完成任务。 |
| `guanjia_stop` | 请求停止在途任务；未得取消回执前为非终态，不强杀。 |

## 仓库结构

```
.mcp.json               MCP 服务声明（默认调用本机 python，开箱即用）
.qoder-plugin/          插件清单
bin/                    宿主钩子与 MCP 启动入口
hooks/                  钩子声明
skills/                 委托策略与工具使用说明
runtime/guanjia/        butler_lib 脚手架就绪态、派工与 SQLite 状态
  drivers/              调用本机执行者的 Node.js 入口
  bridges/              管家自维护的协议桥接脚本
runtime/mcp/            MCP 工具实现与模块化工控面板（panel/）
```

Qoder 插件和独立 MCP 均依赖本机 Python 3.12+ 和 Node.js 18+。
Qoder 插件宿主通过 `.mcp.json` 和 `hooks/hooks.json` 从 PATH 启动 Python。
Node.js 由管家探测，也可在面板设置路径或使用 `GUANJIA_NODE`。

Qoder 插件和独立 MCP 默认使用 `~/.guanjia`。可用 `GUANJIA_DATA_DIR` 显式选择数据目录。
运行目录默认是数据目录下的 `runs`，可用 `GUANJIA_RUNS_ROOT` 单独指定；队列、账号池、
会话与轮次状态统一持久化在数据目录的 `guanjia.db`。

## 常见排障与日志

- **面板无法打开**。确认本机端口可用，或设置 `GUANJIA_PICKER_PORT` 后重启面板。
  浏览器直接打开面板地址即可。
- **模型不可用**。确认执行者已安装、账号已登录，在面板刷新目录并选择可用模型。
- **工作目录被拒绝**。检查数据目录的 `mcp-allowed-roots.json` 和
  `GUANJIA_ALLOWED_ROOTS`。启动入口统一优先读取文件中的非空路径列表。
- **任务未完成或产物未通过**。优先通过 `guanjia_result` 查看回执，或检查
  `~/.guanjia/guanjia.db` 与 `~/.guanjia/runs/<runId>/` 下的执行日志与证据
  （`dispatch-runner.log`、`native-turn.json`、`acceptance-diagnostics.json`、
  以及网页派工的 `browser/`）。

## 从源码开发与运行测试

- 使用 `python -m pip install -e ".[dev]"` 安装开发依赖。需要额外的进程检查能力时，可安装 `python -m pip install -e ".[process-inspection]"`。

- 离线回归测试（无需安装任何外部商业 CLI 客户端）：
  ```bash
  python -m unittest discover -s tests -v
  # 也可以运行：
  pytest
  ```

## License

MIT，见 [LICENSE](LICENSE)。
