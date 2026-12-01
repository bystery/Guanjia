# Guanjia（管家）v1.1 — 本地多执行者派工调度插件

把编码、排查、调研类任务从主对话派发给本机已登录的官方 CLI 脚手架或网页 AI；
主对话只见 `runId` 与最终结果，不背中间过程的上下文。

## 这是什么

一个 Qoder CN / ZCode 宿主的 MCP 插件。主代理通过 `guanjia_dispatch`（单任务）
或 `guanjia_workflow`（DAG 多任务编排）把任务交给统一队列；执行者、模型、账号
由队列自动分配。插件负责账号轮转、在途纠偏与终止、结果验收与完成唤醒。

支持的执行者：

- CLI 脚手架：WorkBuddy、QoderWork CN、Qoder CN、Qoder（国际版）、Codex、
  Antigravity、ZCode（官方客户端 + 本地登录凭据）
- 网页 AI：DeepSeek、Gemini（CDP 驱动独立浏览器档案）

## 重要：这是本地高权限自动化工具

- 派发的任务以你本机已登录账号身份，在项目目录里真实读写、跑命令；默认权限档
  full（等价 CLI 跳过确认模式），产物直接写进项目目录。
- 多任务并发自动创建 `workcopies` 工作副本隔离写冲突——这是目录级复制，
  **不是操作系统沙箱**，不限制执行者的进程、网络或文件系统访问。
- 建议只对常规开发项目目录使用；含敏感凭据目录请自行评估（工作副本复制会跳过
  `.env`、`*.pem`、`*.key` 等常见凭据文件，但这是减少暴露面，不是访问控制）。

## 环境要求

- **仅支持 Windows 10/11**。源码运行需要 Python 3.11+ 和 Node.js 18+。
- 想用哪个 CLI 执行者，就装好并登录哪个官方客户端；网页执行者需要本机 Chrome 或 Edge。

## 安装与快速开始

1. 安装：宿主插件市场安装，或下载 Release 的 zip 本地安装。
2. 打开管家面板 `http://127.0.0.1:18765/`（对话激活插件即可打开；也可在
   仓库根目录执行 `python -X utf8 bin/launch_mcp.py --panel` 脱机启动，端口可用
   `GUANJIA_PICKER_PORT` 覆盖），登录账号、勾选各脚手架的模型顺序。
3. 对话里直接交办任务；派发回执带完成监视命令，挂后台即可在完成时唤醒主对话。
4. 配好后无需再选模型/脚手架/账号；`deepseek_web` / `gemini_web` 为网页咨询直连旁路。

### 其他标准 MCP 宿主

将以下 stdio 配置加入宿主的 MCP 设置，并替换启动脚本为实际绝对路径。

~~~json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/plugins/guanjia/bin/launch_mcp.py"],
      "env": { "GUANJIA_HOST": "auto" }
    }
  }
}
~~~

## 面板与并发配置

- 固定地址 `http://127.0.0.1:18765/`；账号、模型、并发上限都在这里配置。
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
- 本地数据：运行记录在 `guanjia/runs/`（回执、编排状态、工作副本）；可弃临时产物
  2 小时后清理，回执/会话骨架一天后由内置 GC 分批回收；执行者写出的项目文件不受影响。

## 7 个核心工具

| 工具 | 用途 |
| --- | --- |
| `guanjia_status` | 查统一队列水位与可用性（available/maxConcurrency/idleSlots/queuedTasks/directWebBackends/reason）。 |
| `guanjia_dispatch` | 派发单任务，立即返回 `runId`；不指定执行者/模型/账号。 |
| `guanjia_workflow` | 用 `plan.tasks` + `deps` 编排有依赖的多任务。 |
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
runtime/guanjia/        routes.py 执行入口、butler_lib 调度与 SQLite 状态
  drivers/              调用本机执行者的 Node.js 入口
  bridges/              管家自维护的协议桥接脚本
runtime/mcp/            MCP 工具实现与模块化工控面板（panel/）
```

`runtime/node/` 与 `runtime/python/` 是发布包可选注入的随包运行时；直接从 Git 源码运行或开发时，`.mcp.json` 与 `hooks/hooks.json` 默认直接使用本机 `python`（Python 3.11+）与 `node`（Node.js 18+），无需手动修改配置文件。

状态数据统一存放在 `~/.qoder-cn/guanjia/guanjia.db`（SQLite WAL 模式），首次运行会自动无损迁移旧版 `account-pools.json`、`queue-state.json`、`executor-policy.json` 等 JSON 配置。

## 从源码开发与运行测试

- 使用 `python -m pip install -e .` 安装源码模块。需要额外的进程检查能力时，可安装 `python -m pip install -e ".[process-inspection]"`。

- 离线回归测试（无需安装任何外部商业 CLI 客户端）：
  ```bash
  python -m unittest discover -s tests -v
  # 或安装了 pytest 时直接运行：
  pytest
  ```

## License

MIT，见 [LICENSE](LICENSE)。
