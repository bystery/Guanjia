<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="Guanjia — Local Multi-Executor MCP Orchestration Plane" src="docs/assets/hero-dark.svg" width="100%">
</picture>

<br/>

### 只跟 1 个主力 AI 聊天，让它通过 MCP 调度本机多个官方 CLI 与网页 AI 并行干活。

**不用换 IDE，不用手切终端，不用等单账号限流。**<br/>
接入一条标准 stdio MCP，把你本机已安装的官方 CLI 与网页 AI 统一编排起来——由主力 AI 负责拆解任务、并发派工、多账号轮转容灾、隔离工作副本修改，跑通测试且无冲突再合回仓库。

<p>
  <a href="#requirements"><img alt="Windows" src="https://img.shields.io/badge/Platform-Windows-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-0F172A?style=flat-square&logo=python&logoColor=60A5FA"></a>
  <a href="https://nodejs.org/"><img alt="Node.js 22+" src="https://img.shields.io/badge/Node.js-22%2B-0F172A?style=flat-square&logo=nodedotjs&logoColor=4ADE80"></a>
  <a href="https://git-scm.com/"><img alt="Git 2.38+" src="https://img.shields.io/badge/Git-2.38%2B-0F172A?style=flat-square&logo=git&logoColor=FB923C"></a>
  <a href="https://modelcontextprotocol.io/"><img alt="MCP stdio" src="https://img.shields.io/badge/Protocol-MCP_stdio-0F172A?style=flat-square&color=4F46E5"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-0F172A?style=flat-square&color=059669"></a>
</p>

<p>
  <b>简体中文</b> &nbsp;·&nbsp; <a href="README_en.md">English</a>
</p>

<p>
  <a href="#quickstart">快速上手</a> &nbsp;·&nbsp;
  <a href="#executors">内置执行者</a> &nbsp;·&nbsp;
  <a href="#action">派工流水线</a> &nbsp;·&nbsp;
  <a href="#capabilities">核心机制</a> &nbsp;·&nbsp;
  <a href="#vs">定位对比</a> &nbsp;·&nbsp;
  <a href="#reference">技术参考</a>
</p>

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia 本机控制面板" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>内置本机控制面板（<code>127.0.0.1:18765</code>）——管理多账号隔离池、实时并发槽位、5 小时/本周额度探测、限流冷却与模型优先级。</sub>

</div>

---

<a id="quickstart"></a>

## 快速上手

> [!NOTE]
> 需要 **Windows** 环境、**Python 3.12+**、**Node.js 22+**、**Git 2.38+**，以及至少一个本机已安装的官方目标 CLI（使用网页执行者需 Chrome 或 Edge）。

### 1. 安装

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. 注册到任意 stdio MCP 宿主

将以下配置加入 **Claude Code / Cursor / Codex / Antigravity / Qoder / WorkBuddy / ZCode** 等 stdio MCP 客户端：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "guanjia-mcp"
    }
  }
}
```

> [!TIP]
> 若宿主找不到 `guanjia-mcp`（通常因 Python `Scripts` 目录未加入 `PATH` 或使用了虚拟环境），可填写 `guanjia-mcp.exe` 的完整路径，或使用下方 [技术参考](#reference) 中的「源码直启」配置。

### 3. 在本机面板登录账号并派工

宿主连上 `guanjia-mcp` 后，控制面板自动监听 **`http://127.0.0.1:18765/`**：

- 在主对话中让 AI 调用 **`guanjia_panel`**（自动用默认浏览器打开）；
- 或在终端前台独立运行 `guanjia-panel`（后台常驻与开机自启见 [技术参考](#reference)）。

在面板中登录本机官方 CLI 账号（或点击拉起网页专用调试浏览器）、排好模型优先级与并发上限，回到原聊天窗口即可开始派工。

---

<a id="executors"></a>

## 内置执行者

- **指挥官（MCP 宿主）**：任意支持 stdio MCP 的工具，如 **Claude Code、Cursor、Codex、Antigravity、Qoder、WorkBuddy、ZCode**。
- **执行者（本地工作后端）**：内置 **6 款本地官方 CLI（共 9 个国际/国内/工作版后端）+ 2 个网页只读执行者**。

| 类型 | 产品 | 后端标识 | 能力说明 |
| :--- | :--- | :--- | :--- |
| **CLI** | **Codex** | `codex` | 隔离多账号池 · 5 小时 / 本周额度探测 · 原生 `app-server` 续聊 |
| **CLI** | **Antigravity** | `antigravity` | 隔离多账号池 · 额度与模型目录同步 · ACP 托管会话 |
| **CLI** | **Qoder 系列**（国际 / 国内 / Work） | `qoder`, `qoder_cn`, `qoderwork_cn` | 隔离多账号池 · 原生 SDK 桥接 · 思考档与上下文窗口配置 |
| **CLI** | **WorkBuddy 系列**（国内版 / AI） | `workbuddy`, `workbuddy_ai` | 隔离多账号池 · 结构化鉴权容灾 · 思考档与上下文窗口配置 |
| **CLI** | **ZCode** | `zcode` | 隔离多账号池 · App Server 桥接 · BigModel / Z.ai 双登录 |
| **CLI** | **妙手（CatPaw）** | `miaoshou` | 隔离多账号池 · 原生模型目录与额度同步 |
| **网页** | **DeepSeek 网页** | `deepseek_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线防重发日志 |
| **网页** | **Gemini 网页** | `gemini_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线防重发日志 |

---

<a id="action"></a>

## 一次多执行者派工流水线

在平时使用的主力 AI 对话框里发出一句目标：

> *“重构订单折扣引擎并同步改造账单导出服务，跑通测试后做独立对抗审查，给出真实 diff 和测试输出。”*

Guanjia 在本机后台按依赖 DAG 编排完整链路：两路写任务在各自隔离副本里并行改造独立模块并跑通单测，网页执行者同步梳理边界反例；写任务验收无冲突合回主仓库后，下游自动触发独立对抗审查，最终汇总真实结果回原窗口。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.png">
  <img alt="Guanjia 多执行者 DAG 派工与验收流水线" src="docs/assets/workflow-zh-dark.png" width="100%">
</picture>
</div>

<br/>

- **限流容灾**：单号触发限流后自动进入短暂冷却，队列无缝切至池内下一个健康账号；原会话卡壳时可通过 `sessionHandoff` 携带目标开启新会话接力。
- **取消与断点续跑**：`guanjia_stop` 精准取消在途或排队任务；主窗口断开后可通过 `guanjia_workflow_resume` 按 `cwd` 或 `workflowId` 恢复未完成的 DAG。

---

<a id="capabilities"></a>

## 核心机制与工程亮点

### 隔离多账号池与负载均衡
- **独立凭据档案**：每个执行者可挂载多个独立账号，凭据隔离存于 `~/.guanjia/native-accounts`，不修改本机日常桌面客户端的登录态。
- **动态调度与容灾**：支持全局最大并发与单账号并发上限，按负载比和空闲度自动路由；支持 `NOT_SENT` 自动换号重试、限流短冷却、确认鉴权失效立即跳过，以及 `sessionHandoff` 接力。

### 并发写隔离、客观验收与三方安全合回
- **Git 仓库**：对当前实时工作区（含未提交改动）生成基线快照，拉起独立 detached **Git Worktree** 并行执行（遵循 `.gitignore` 并排除 `.butler-workflow*`）。
- **非 Git 目录**：创建独立**过滤工作副本**（自动跳过 `.env`、`.env.*`、`*.pem` / `*.key` / `*.pfx` / `*.p12` / `id_rsa*`、`node_modules`、`.venv`、常见构建目录及符号链接/Junction），并借助内部临时 bare Git 对象库同样完成三方冲突检测。
- **客观验收门禁**：支持声明 `expectedArtifacts` 与 `acceptance`（`file_contains`、`file_not_empty`、`reply_non_empty`、`reply_contains` 及白名单 `python`/`node` 测试脚本实跑，`shell=False`）。全部通过且 `git merge-tree --write-tree` 无冲突后串行合回；存在冲突时保留 `task.diff` / `conflict.diff`，绝不覆盖本地文件。

### 声明式 DAG、防递归护栏与 100% 本地运行
- **DAG 编排引擎（`guanjia_workflow`）**：支持 `tasks` / `stages`、`deps` 依赖声明、`maxParallel`（1–16）并发控制、`guanjia_workflow_resume` 断点续跑与 `guanjia_stop` 精准取消。
- **3 套内置 MCP Prompts**：
  - `guanjia_delegate`：按管家策略拆解、派发并核验目标；
  - `guanjia_investigate`：只读源码调研与根因定位，要求输出带 `文件:行号` 的调用链；
  - `guanjia_review`：独立只读对抗审查，输出 `VERDICT: PASS` 或 `VERDICT: FIX_REQUIRED`（含文件行号与最小复现）。
- **本地直连与防递归**：100% 本机进程编排，无远程中转服务；控制面板仅监听 `127.0.0.1` 并注入实例级动作密钥；所有执行者子进程自动注入 `GUANJIA_HOOK_ROLE=worker` 隐藏 Guanjia 工具，从协议层阻断递归套娃。

### 可视化模型优先级与执行权限
在控制面板中可通过 `↑` / `↓` 调整各执行者的模型优先级，按需配置思考档与上下文窗口，并按执行者切换 **全自动（`full`）** 或 **允许编辑（`accept-edits`）**：

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-models.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-models-light.png">
  <img alt="Guanjia 模型优先级与执行权限配置弹窗" src="docs/assets/panel-models.png" width="76%">
</picture>
</div>

---

<a id="vs"></a>

## 定位对比：与 T3 Code、Magpie、原生 Subagents

[T3 Code](https://github.com/pingdotgg/t3code) 是多线程 Agent 客户端，[Magpie](https://github.com/yetone/magpie) 是本地 HTTP API 代理，宿主原生 Subagents 仍受限于单一厂商账号体系；**Guanjia（管家）** 处于 MCP 编排层，不替换你的 IDE/CLI，让主力 AI 直接调度本机跨厂商官方 CLI 与多账号池。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-zh-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia 架构对比" src="docs/assets/compare-zh-dark.svg" width="100%">
</picture>
</div>

<br/>

| 对比维度 | T3 Code | Magpie | Guanjia（管家） |
| :--- | :--- | :--- | :--- |
| **定位** | 多线程 Agent 客户端 | 本地 HTTP API 代理 | **跨 CLI / 跨账号的 MCP 编排层** |
| **调度主体** | 人工切窗与审批 | 单一工具单线程执行 | **主力 AI** 自动拆解、派发与验收 |
| **是否需要更换宿主** | 需要（切至 T3 Code 界面） | 不需要（改 Base URL） | **不需要**（配置 1 条 stdio MCP） |
| **调度对象** | 人工开启的多个 Agent 线程 | 模型 HTTP API 额度 | **本机官方 CLI 工具链 + 网页只读 AI** |
| **并发写隔离与合回** | 人工管理分支与合并 | 不涉及（纯请求转发） | **脏工作区快照 + 自动验收 + 三方无冲突合回** |
| **多阶段协作与防失控** | 人工按步骤推进 | 无 | **声明式 DAG · 断点续跑 · 递归调用阻断** |

> [!TIP]
> **三者正交，可以组合使用**：喜欢 **T3 Code** 的多端审批界面，可在其主力 Agent 内挂载 Guanjia MCP 向下扩展多账号并行队列；已在用 **Magpie** 为主力模型供油时，Magpie 负责主力续航，Guanjia 负责将并行改造、源码调研与独立审查分派给本机其他官方 CLI。

---

<a id="requirements"></a>

## 环境要求

| 依赖 | 最低版本 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | **Windows** | 已在 `windows-latest` CI 持续验证 |
| **Python** | **3.12+** | 运行 MCP 服务端、SQLite 调度队列与本机控制面板 |
| **Node.js** | **22+** | 运行 CLI 桥接驱动及网页 CDP 驱动（依赖全局 `WebSocket`） |
| **Git** | **2.38+** | Worktree 隔离快照与三方安全合回（`git merge-tree --write-tree`） |
| **Chrome / Edge** | *(可选)* | 使用 `deepseek_web` / `gemini_web` 时需要 |

---

<a id="reference"></a>

## 技术参考与排查

<details>
<summary><b>系统架构总览</b></summary>

<br/>
<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/arch-zh-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/arch-zh-light.png">
  <img alt="Guanjia 系统架构总览" src="docs/assets/arch-zh-dark.png" width="100%">
</picture>
</div>

</details>

<details>
<summary><b>8 个公开 MCP 工具、内置资源与 Prompt 模板</b></summary>

### 公开工具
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

### 内置协议能力
- **握手引导（`initialize.instructions`）**：连接时自动注入精简派工与真实代码验收规范。
- **标准 `resources`**：`guanjia://guide/strategy`、`guanjia://guide/tools`（实时同步可用执行者），以及 `ui://guanjia/model-picker.html`（MCP App 内嵌面板）。
- **标准 `prompts`**：`guanjia_delegate`、`guanjia_investigate`、`guanjia_review`。

</details>

<details>
<summary><b>源码直启、后台面板守护、开机自启与环境变量</b></summary>

### 方式二：不执行 `pip install`，直接从源码目录启动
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

### 源码目录常用命令（在克隆的仓库根目录执行）
```bash
# 检查运行环境、版本与 MCP 指南状态
python -X utf8 bin/launch_mcp.py --probe

# 后台常驻启动 / 停止配置面板（关掉终端也能保持运行）
python -X utf8 bin/launch_mcp.py --panel-start
python -X utf8 bin/launch_mcp.py --panel-stop

# 管理 Windows 当前用户开机自启（HKCU\...\Run）
python -X utf8 bin/launch_mcp.py --autostart on
python -X utf8 bin/launch_mcp.py --autostart status
python -X utf8 bin/launch_mcp.py --autostart off
```

### 环境变量
| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `GUANJIA_DATA_DIR` | `~/.guanjia` | 数据目录（SQLite 状态库、隔离账号档案与日志） |
| `GUANJIA_RUNS_ROOT` | `<GUANJIA_DATA_DIR>/runs` | 运行记录与工作流产物目录 |
| `GUANJIA_PICKER_PORT` | `18765` | 面板监听端口（`guanjia-mcp --no-panel` 可禁用监听） |
| `GUANJIA_ALLOWED_ROOTS` | *(空)* | 允许的工作区根目录（存在 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` 时优先读文件） |
| `GUANJIA_NODE` | `PATH` 中的 `node` | 显式指定 `node` 可执行文件路径 |

### 常见问题排查
- **执行者不可用**：调用 `guanjia_panel`（或访问 `http://127.0.0.1:18765/`）检查 CLI 安装路径、账号登录态、Node.js 22+ 或网页调试浏览器连接。
- **工作目录被拒**：将项目根目录加入 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`（或 `GUANJIA_ALLOWED_ROOTS`）后重试。
- **任务验收失败**：调用 `guanjia_result` 查看 `error`、`acceptance.errors` 与 `runnerLog`。

</details>

<details>
<summary><b>开发与测试</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

<div align="center">

**[MIT License](LICENSE)** &nbsp;·&nbsp; **[Security Policy](SECURITY.md)** &nbsp;·&nbsp; Local Multi-Executor MCP Orchestration Plane

</div>
