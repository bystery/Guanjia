<div align="center">

# 🎩 Guanjia（管家）

### 别再自己手切 5 个 AI 窗口了——让你正在用的 AI 编程助手，一键带一支本地开发小队。

**一个通用本地 MCP 调度服务：把你已经买过/登录过的 CLI 与网页 AI 订阅全部池化起来——多账号隔离容灾、Git Worktree 写隔离、客观自动验收合回、多任务 DAG 编排。**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Node.js 18+](https://img.shields.io/badge/Node.js-18%2B-339933?style=for-the-badge&logo=nodedotjs&logoColor=white)](https://nodejs.org/)
[![MCP](https://img.shields.io/badge/Protocol-MCP_stdio-6E56CF?style=for-the-badge)](https://modelcontextprotocol.io/)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D6?style=for-the-badge&logo=windows&logoColor=white)](#环境要求)
[![MIT License](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)

**[简体中文](README.md)** · **[English](README_en.md)**

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia 本机控制面板" src="docs/assets/panel-dark.png" width="92%">
</picture>

*内置本机控制面板（`127.0.0.1:18765`）——实时并发槽位、多账号 5 小时/周额度监控、自动冷却容灾，一站管理 11 个 CLI 与网页执行者。*

</div>

---

## 😩 你是不是也经常遇到这些事？

- **代码改到一半撞上 5 小时/周限流墙**——但你电脑里其实还有好几个闲置账号或订阅（Codex、Antigravity、Qoder、WorkBuddy、ZCode、妙手、DeepSeek、Gemini）在吃灰。
- **想让 3–4 个 AI 并行干活**，但自己手切终端、建 Worktree、解合并冲突累得半死，还经常遇到子 Agent 嘴上说 *“修好了！”* 结果测试根本没过。
- **最贵的主力模型上下文全烧在杂活上**——查代码、改样板、做机械审查还没干完，主力窗口就撑爆了。
- **不想为了多 Agent 换掉自己最顺手的 IDE 或 CLI**。

**Guanjia（管家）一次解决这四个痛点，而且不让你换工具。**
只需要把一条标准 MCP 配置加进你正在用的 **Claude Code、Codex、Antigravity、Qoder、WorkBuddy、ZCode、Cursor 或任意 stdio MCP 宿主**：你的主对话 AI 当 **项目主控**，Guanjia 负责把真实任务分发、隔离、验收并安全合回。

---

## ⚡ 30 秒极速上手

### 1. 安装

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. 加进任意 MCP 宿主

把这段 JSON 粘进 Claude Code / Codex / Antigravity / Qoder / WorkBuddy / ZCode / Cursor 等宿主的 MCP 配置：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "guanjia-mcp"
    }
  }
}
```

### 3. 打开面板连上账号，直接开派

```bash
guanjia-panel
```

*（或者直接在对话里跟 AI 说一句：“帮我打开 `guanjia_panel`”，浏览器会自动打开 `http://127.0.0.1:18765/`。）*

在面板里连上你已有的 CLI 或网页 AI 账号、排好模型优先级和并发数，回到你平时聊天的地方就能直接让主 AI 派工了！

---

## ✨ 核心体验

### 🔄 多账号池化 + 自动容灾，告别写一半撞限流
- **原生账号隔离池**：每个执行者可挂载多个独立账号，凭据隔离存在 `~/.guanjia/native-accounts`，完全不污染你的桌面软件登录态。
- **额度感知与无缝接力**：支持全局/单号并发上限、按负载比轮转、`NOT_SENT` 自动切换、限流自动冷却、确认鉴权失效立即跳过，以及原会话撞限流/失效时的 `sessionHandoff` 续聊接力。

### 🛡️ 并行改代码，绝不把你的仓库改烂
- **写任务默认进沙箱副本**：CLI 写任务自动在独立 **Git Worktree 或过滤工作副本** 里执行（自动跳过 `.env`、密钥/证书、`node_modules`、`.git` 与符号链接）。
- **过验收、无冲突才合回**：支持 `expectedArtifacts` 与 `acceptance` 多维自动验收（文件内容、非空、回复匹配或实跑测试脚本）。全部通过且无冲突才串行合回你的真实 `cwd`；有冲突则保留 diff 路径绝不覆盖。

### 🔀 一句话拆成多阶段工程小队（DAG 工作流）
- **声明式 DAG 编排（`guanjia_workflow`）**：支持任务依赖、分阶段与并发度控制（`maxParallel` 1–16），中断了可用 `guanjia_workflow_resume` 断点续跑，也能随时 `guanjia_stop` 精准取消。
- **开箱即用的角色模板**：内置 **派工拆解**（`guanjia_delegate`）、**只读源码定位**（`guanjia_investigate`）与 **独立对抗审查**（`guanjia_review`，强制输出 `VERDICT: PASS / FIX_REQUIRED` 与最小复现）。
- **防套娃递归护栏**：后台子进程自动携带 `GUANJIA_HOOK_ROLE=worker`，即使子 CLI 也装了管家 MCP，服务端也会直接隐藏全部工具并拒绝调用，杜绝无限递归派工。

### 🎛️ 可视化模型优先级 & 权限控制
在控制面板里直接排序每个执行者的模型优先级、调节推理强度与上下文窗口，并自由切换 **全自动（`full`）** 或 **仅允许编辑（`accept-edits`）** 权限档：

<div align="center">
  <img alt="Guanjia 模型优先级与执行权限弹窗" src="docs/assets/panel-models.png" width="76%">
</div>

---

## 🧩 内置 11 个执行者（海外 + 国内 AI 编程生态通吃）

完整保留各 CLI 自带的工具链、代码能力与订阅权益，同时打通 DeepSeek / Gemini 网页版（Chrome / Edge 远程调试）：

| 类型 | 执行者 | 后端标识 | 亮点 |
| :--- | :--- | :--- | :--- |
| 🖥️ **CLI** | **Codex** | `codex` | 隔离多账号池 · 5 小时/本周额度实时探测 |
| 🖥️ **CLI** | **Antigravity** | `antigravity` | 隔离多账号池 · 额度与模型目录同步 |
| 🖥️ **CLI** | **Qoder / Qoder CN / QoderWork CN** | `qoder`, `qoder_cn`, `qoderwork_cn` | 隔离多账号池 · 原生 SDK 桥接 |
| 🖥️ **CLI** | **WorkBuddy 国内版 / WorkBuddy AI** | `workbuddy`, `workbuddy_ai` | 隔离多账号池 · 结构化鉴权与容灾识别 |
| 🖥️ **CLI** | **ZCode** | `zcode` | 隔离多账号池 · App Server 桥接 |
| 🖥️ **CLI** | **妙手（CatPaw）** | `miaoshou` | 隔离多账号池 · 模型目录与额度同步 |
| 🌐 **网页** | **DeepSeek 网页** | `deepseek_web` | 只读分析/文字问答（CDP 调试浏览器） |
| 🌐 **网页** | **Gemini 网页** | `gemini_web` | 只读分析/文字问答（CDP 调试浏览器） |

---

## 🧭 和 T3 Code、Magpie 有什么区别？

它们其实在**三个完全不同的层**，并不互斥，甚至可以配合使用：

| | **T3 Code** | **Magpie** | **🎩 Guanjia（管家）** |
| :--- | :--- | :--- | :--- |
| **所在层** | 独立桌面 / Web 多线程工作台 UI | 本地 HTTP 模型 API 聚合网关 | **通用 MCP 执行调度 & DAG 编排层** |
| **使用方式** | 切到新客户端，人手动管理多个窗口 | 把各工具的 Base URL 指向本地代理 | **留在你最顺手的宿主里**，主 AI 通过 MCP 自动派工 |
| **池化对象** | 人工驱动的各 Agent 线程 | HTTP 层的模型额度与 Key | **原生 CLI Agent 整机能力 + 网页 AI** |
| **并发写保护** | 人工管理 Worktree 与 PR | 无（纯 API 转发） | **自动副本隔离 + 客观自动验收通过才合回** |
| **任务编排** | 人工拆分 / 单线程 | 单次请求级容灾切换 | **声明式多阶段 DAG + 断点续跑 + 防递归隔离** |

```mermaid
flowchart LR
    Host["你最顺手的 MCP 宿主<br/>Claude Code · Codex · Qoder · Antigravity · Cursor"]
    MCP["🎩 Guanjia MCP<br/>8 个工具 · 内置指南 · 防递归护栏"]
    Panel["🎛️ 本机控制面板<br/>127.0.0.1:18765"]
    Queue["⚡ SQLite 调度队列 &<br/>多账号隔离池"]
    Safe["🛡️ 隔离工作副本<br/>+ 自动验收 & 串行安全合回"]
    Fleet["🖥️ 9 个 CLI + 🌐 2 个网页执行者<br/>Codex · Antigravity · Qoder · WorkBuddy · ZCode · 妙手 · DeepSeek · Gemini"]

    Host <-->|"stdio MCP"| MCP
    Panel <-->|"loopback HTTP"| Queue
    MCP --> Queue
    Queue --> Safe
    Safe --> Fleet
```

---

## 📋 环境要求

- **操作系统**：Windows *（Windows 优先，已在 `windows-latest` CI 持续验证）*
- **运行环境**：Python **3.12+**、Node.js **18+**
- **可选**：开启远程调试端口的 Chrome 或 Edge *（仅使用网页执行者时需要）*

> [!NOTE]
> Guanjia 完全在你的本地 Windows 环境下运行，不倒卖 Token、不经手任何第三方中转服务器。账号隔离、回环面板鉴权与执行权限边界详见 [SECURITY.md](SECURITY.md)。

---

## 📚 进阶参考与排查

<details>
<summary><b>🔧 8 个公开 MCP 工具、内置资源与 Prompt 模板</b></summary>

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
<summary><b>⚙️ 源码直启、后台面板守护、开机自启与环境变量</b></summary>

### 方式二：不安装，直接从源码目录启动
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

### 常用命令行工具
```bash
# 检查运行环境、版本与 MCP 指南状态
python -X utf8 bin/launch_mcp.py --probe

# 后台常驻启动 / 停止配置面板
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
| `GUANJIA_PICKER_PORT` | `18765` | 面板监听端口（启动加 `--no-panel` 可禁用监听） |
| `GUANJIA_ALLOWED_ROOTS` | *(空)* | 允许的工作区根目录（存在 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` 时优先读文件） |
| `GUANJIA_NODE` | `PATH` 中的 `node` | 显式指定 `node` 可执行文件路径 |

### 常见问题排查
- **执行者不可用**：调用 `guanjia_panel`（或访问 `http://127.0.0.1:18765/`）检查 CLI 安装路径、账号登录态或网页调试浏览器连接。
- **工作目录被拒**：将项目根目录加入 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`（或 `GUANJIA_ALLOWED_ROOTS`）后重试。
- **任务验收失败**：调用 `guanjia_result` 查看 `error`、`acceptance.errors` 与 `runnerLog`。

</details>

<details>
<summary><b>🧪 开发与测试</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

## 📄 License

[MIT](LICENSE) — 献给不想再一个人被限流墙卡住、想让手头所有 AI 订阅协同干活的开发者。
