<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="Guanjia — Local Multi-Executor MCP Orchestration Plane" src="docs/assets/hero-dark.svg" width="100%">
</picture>

<br/>

### 只跟 1 个主力 AI 聊天，让它自己带一支本地多账号 AI 施工队并行干活。

**不用换 IDE，不用手切终端，不用被限流打断。**<br/>
加一条标准 MCP，把你手头买过、领过的本地 CLI 与网页 AI 订阅全拧成一支团队——由你的主力 AI 自动拆活并行派工、多账号轮转容灾、隔离副本防改烂、跑通测试才合回。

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
  <a href="#vs">3 秒对比 T3 Code / Magpie</a> &nbsp;·&nbsp;
  <a href="#why">为什么需要它</a> &nbsp;·&nbsp;
  <a href="#action">实战流水线</a> &nbsp;·&nbsp;
  <a href="#quickstart">30 秒上手</a> &nbsp;·&nbsp;
  <a href="#executors">11 个执行者</a> &nbsp;·&nbsp;
  <a href="#reference">技术参考</a>
</p>

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia 本机控制面板" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>内置本机控制面板（<code>127.0.0.1:18765</code>）——实时并发槽位、多账号 5 小时/本周额度探测、限流短暂冷却与一键恢复，一站管理 11 个本地 CLI 与网页执行者。</sub>

</div>

---

<a id="vs"></a>

## 🥊 3 秒看懂：和 T3 Code、Magpie 到底有什么区别？

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-zh-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia 架构对比" src="docs/assets/compare-zh-dark.svg" width="100%">
</picture>
</div>

<br/>

假设你电脑里同时有 **Claude Code、Codex、Qoder 和 DeepSeek**，现在要重构一个大模块并补齐单测——三个工具的做法完全不是一回事：

- **[T3 Code](https://github.com/pingdotgg/t3code) = 换了个多屏监控室，你亲自当包工头**<br/>
  给你一个新的桌面/网页/手机界面，由**你亲手**拆需求、开 3 个 Agent 窗口、切来切去盯进度、点批准，干完再自己处理分支与合并。
- **[Magpie](https://github.com/yetone/magpie) = 给 1 辆车装了个大油箱**<br/>
  把你买的多个订阅合并成一个本地 API 代理地址，喂给**某 1 个** AI 工具用。这个号额度满了自动切下一个号——**解决的是“不断电”，车还是那一辆，不会替你拆任务并行写代码**。
- **Guanjia（管家） = 给你的主力 AI 配一支施工队，它替你当包工头**<br/>
  **你不用换软件**，继续留在平时最顺手的 Claude Code / Cursor / Codex / Qoder 里，只跟 1 个主 AI 聊天。由主 AI 自动拆活，通过 MCP 同时派给你电脑里所有原生 CLI 和网页 AI 并行干；改代码进隔离副本互不踩脚，跑通测试、无冲突才合回，你只管验收最终 diff。

| 对比维度 | T3 Code | Magpie | Guanjia（管家） |
| :--- | :--- | :--- | :--- |
| **一句话比喻** | 换个大屏监控室 | 给 1 辆车装大油箱 | **给主力 AI 配一支本地施工队** |
| **谁来拆活、盯进度？** | **你自己**手动切窗口 | 还是单个工具自己干 | **你的主力 AI** 自动拆活、派工、验收 |
| **要不要换掉当前 IDE？** | 要（切到 T3 Code 界面） | 不用（改工具的 Base URL） | **不用**（加 1 条 MCP 留在原地） |
| **调动的是什么能力？** | 人工开启的多个 Agent 线程 | 纯 HTTP 模型 API 额度 | **本地原生 CLI 完整工具链 + 网页版 AI** |
| **并行改代码会踩脚吗？** | 需人工管分支与合并 | 不涉及（纯请求转发） | **自动隔离副本 + 跑通验收 + 三方无冲突合回** |
| **多阶段协作与防失控** | 人工盯完一步接一步 | 无 | **内置 DAG 依赖编排 · 断点续跑 · 零递归套娃护栏** |

> [!TIP]
> **三者完全不冲突，甚至可以叠 Buff：**
> - 喜欢 **T3 Code** 的桌面/手机端审批体验？可以在 T3 Code 里的主力 Agent 挂上 Guanjia MCP，让单条线程也能向下拉起整支多账号并行队。
> - 已经在用 **Magpie** 给主力模型续命？Magpie 保证你的主 AI 不断电，Guanjia 帮它把查源码、并行改模块、跑独立对抗审查统统外包给本机所有 CLI 与网页订阅。

---

<a id="why"></a>

## 💡 装上之后，解决哪些真实痛点？

| 没装 Guanjia 之前 | 装上 Guanjia 之后 |
| :--- | :--- |
| **重构成效刚出一半，撞上 5 小时 / 周限流墙**，电脑里其他订阅和备用号都在吃灰 | **多账号隔离池 + 自动轮转容灾**：按执行者负载比与空闲度自动均衡派发，限流短暂冷却、确认鉴权失效秒跳过，原会话卡壳还能 `sessionHandoff` 带着原始目标无缝接力 |
| **想让 3–4 个 AI 并行写代码**，手切终端、手建 Worktree、手动解冲突累到怀疑人生 | **脏工作区也能开隔离副本 + 三方安全合回**：写任务默认基于当前实时工作区（含未提交改动）自动拉起隔离副本并行执行；仅当验收通过且无冲突时串行合回，有冲突保留 `task.diff` / `conflict.diff` 绝不覆盖本地代码 |
| **子 Agent 嘴硬说“已修复！”**，结果根本没跑测试或者直接全挂 | **客观自动验收门禁**：支持声明 `expectedArtifacts` 与 `acceptance`（校验文件内容、原生回复或安全白名单实跑 `python`/`node` 测试脚本），验收不过绝不合回 |
| **昂贵的主力模型上下文全烧在搜代码和体力活上**，架构还没聊完窗口就爆了 | **主力聚焦决策，杂活全部外包**：源码调研、并行编码、独立对抗审查全部派发出去，主窗口只看结构化结论、测试输出与真实 diff |
| **怕装了一堆多 Agent 工具把原桌面软件登录态搞乱**，或者子进程无限递归烧光额度 | **凭据完全隔离 + 防递归护栏**：所有账号凭据独立存于 `~/.guanjia/native-accounts`，不碰本机桌面登录态；子进程强制注入 `GUANJIA_HOOK_ROLE=worker` 自动隐藏工具，彻底杜绝套娃 |

---

<a id="action"></a>

## 🎬 一次真实派工长什么样？

你留在平时习惯的 **Claude Code / Cursor / Codex / Antigravity / Qoder** 对话框里，只发一句大白话：

> *“帮我重构订单结算模块，补齐单元测试，顺便做一次独立对抗审查，最后把真实测试输出和 diff 给我。”*

Guanjia 在后台替你的主 AI 跑完这一整条流水线：

```mermaid
flowchart LR
    User["👤 你在原宿主发一句话"] --> Lead["🧠 主力 AI（Tech Lead）<br/>调 guanjia_status 查空闲槽位<br/>调 guanjia_workflow 提交 DAG"]

    Lead --> W1["🖥️ Codex #1<br/>独立 Worktree 改核心逻辑"]
    Lead --> W2["🖥️ Qoder #1<br/>独立 Worktree 写单元测试"]
    Lead --> W3["🌐 DeepSeek 网页<br/>只读梳理边界与异常路径"]

    W1 --> Gate["✅ 自动验收 + 三方安全合回<br/>白名单实跑测试 · 校验交付文件<br/>无冲突才串行合回原仓库"]
    W2 --> Gate
    W3 --> Review

    Gate --> Review["🔍 独立对抗审查（guanjia_review）<br/>换另一路执行者找反例<br/>输出 VERDICT: PASS / FIX_REQUIRED"]
    Review --> Done["📦 主力 AI 汇总真实 diff 与测试结果交付给你"]
```

- **某个账号中途撞限流？** 自动短暂冷却并把任务切到池里下一个健康账号，完全不用你手动重试。
- **改到一半想取消，或者主窗口意外断开？** `guanjia_stop` 精准取消在途/排队任务；`guanjia_workflow_resume` 按工作区或 `workflowId` 断点续跑。

---

<a id="quickstart"></a>

## ⚡ 30 秒极速上手

### 第 1 步：安装

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 第 2 步：加进你正在用的 stdio MCP 宿主

把这段 JSON 粘进 **Claude Code / Codex / Antigravity / Qoder / WorkBuddy / ZCode / Cursor** 等任意支持 stdio MCP 的客户端配置中：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "guanjia-mcp"
    }
  }
}
```

> [!NOTE]
> 如果宿主提示找不到 `guanjia-mcp`（常见于 Windows 下 Python `Scripts` 目录未加入 `PATH` 或使用了虚拟环境），可填写 `guanjia-mcp.exe` 的完整路径，或直接在下方 [技术参考](#reference) 中使用「源码直启」配置。

### 第 3 步：打开控制面板连上账号，直接开派

宿主连上 `guanjia-mcp` 后，本机控制面板会自动在 **`http://127.0.0.1:18765/`** 启动：

- 在聊天框里跟 AI 说一句：**“帮我打开 `guanjia_panel`”**（自动弹出浏览器）；
- 或在终端独立运行 `guanjia-panel`（前台常驻，关闭终端会停止该面板实例）。

在面板里登录你已有的 CLI 账号（或点击打开网页专用调试浏览器）、排好模型优先级和并发数，回到原来的聊天窗口就能直接派工。

---

<a id="executors"></a>

## 🧩 内置 11 个执行者（海外 + 国内生态通吃）

> **分清两个角色，少走弯路：**
> - **指挥官（MCP 宿主）**：任意支持 stdio MCP 的工具都可以当主力指挥官——比如 **Claude Code、Cursor、Codex、Antigravity、Qoder、WorkBuddy、ZCode**。
> - **执行者（被调度的施工队）**：下面这 **9 个本地 CLI + 2 个网页 AI** 是 Guanjia 内置驱动的干活队员（完整保留每个 CLI 原生代码工具链与订阅权益）。

| 类型 | 执行者 | 后端标识 | 能力亮点 |
| :--- | :--- | :--- | :--- |
| 🖥️ **CLI** | **Codex** | `codex` | 隔离多账号池 · 5 小时 / 本周额度探测 · 原生 `app-server` 续聊 |
| 🖥️ **CLI** | **Antigravity** | `antigravity` | 隔离多账号池 · 额度与模型目录同步 · ACP 托管会话 |
| 🖥️ **CLI** | **Qoder / Qoder CN / QoderWork CN** | `qoder`, `qoder_cn`, `qoderwork_cn` | 隔离多账号池 · 原生 SDK 桥接 · 支持上下文窗口与思考档 |
| 🖥️ **CLI** | **WorkBuddy 国内版 / WorkBuddy AI** | `workbuddy`, `workbuddy_ai` | 隔离多账号池 · 结构化鉴权容灾 · 支持上下文窗口与思考档 |
| 🖥️ **CLI** | **ZCode** | `zcode` | 隔离多账号池 · App Server 桥接 · 支持 BigModel / Z.ai 双登录 |
| 🖥️ **CLI** | **妙手（CatPaw）** | `miaoshou` | 隔离多账号池 · 原生模型目录与额度同步 |
| 🌐 **网页** | **DeepSeek 网页** | `deepseek_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线重连防重发 |
| 🌐 **网页** | **Gemini 网页** | `gemini_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线重连防重发 |

---

<a id="capabilities"></a>

## ✨ 进阶能力一览

### 🔄 隔离多账号池 + 负载均衡与容灾
- **不污染桌面软件**：每个执行者可挂载多个独立账号，隔离凭据存放在 `~/.guanjia/native-accounts`，与你日常使用的桌面客户端完全分开。
- **稳健容灾机制**：支持全局最大并发 & 单账号并发上限、按执行者负载比与空闲度自动轮转、`NOT_SENT` 自动换号重试、限流短暂冷却、确认鉴权失效立即跳过，以及原会话失效/限流时通过 `sessionHandoff` 携带原始目标开启新会话接力。

### 🛡️ 并发写隔离 + 三方安全合回
- **Git 仓库**：对当前实时工作区（含未提交本地改动）生成临时基线快照，拉起独立 detached **Git Worktree** 执行（遵循仓库 `.gitignore` 并排除 `.butler-workflow*`）。
- **非 Git 目录**：创建独立**过滤工作副本**（自动跳过 `.env`、`.env.*`、`*.pem`/`*.key`/`*.pfx`/`*.p12`/`id_rsa*`、`node_modules`、`.venv`、构建输出目录与符号链接/Junction），并借助内部临时 Git 对象库同样完成三方冲突检测。
- **客观验收门禁**：支持 `expectedArtifacts` 与 `acceptance`（`file_contains`、`file_not_empty`、`reply_non_empty`、`reply_contains` 与白名单 `script` 实跑校验，`shell=False`）。全部通过且无冲突才串行合回原 `cwd`；发生冲突则保留 `task.diff` / `conflict.diff`，绝不硬覆盖。

### 🔀 声明式 DAG 工作流 + 3 套开箱即用角色模板
- **多阶段 DAG（`guanjia_workflow`）**：声明 `tasks` / `stages` 与 `deps` 依赖，支持 `maxParallel`（1–16）并发度控制，可按 `cwd` / `workflowId` 断点续跑（`guanjia_workflow_resume`）或精准取消（`guanjia_stop`）。
- **内置 MCP Prompts**：
  - `guanjia_delegate`：按管家策略拆解、派发并核验目标；
  - `guanjia_investigate`：只读源码调研与 Bug 根因定位，要求输出带 `文件:行号` 的调用链；
  - `guanjia_review`：独立只读对抗审查，强制输出 `VERDICT: PASS` 或 `VERDICT: FIX_REQUIRED`（含文件行号与最小复现）。

### 🎛️ 可视化模型优先级 & 执行权限档位
在控制面板里点击 `↑` / `↓` 调整每个执行者的模型优先级顺序、按需配置思考档（推理强度）与上下文窗口（视执行者支持），并按执行者切换 **全自动（`full`，默认）** 或 **仅允许编辑（`accept-edits`，具体限制遵循各 CLI 原生权限机制）**：

<div align="center">
  <img alt="Guanjia 模型优先级与执行权限设置弹窗（示意图）" src="docs/assets/panel-models.png" width="74%">
</div>

---

<a id="requirements"></a>

## 📋 环境要求与安全边界

| 依赖 | 最低版本 | 用途 |
| :--- | :--- | :--- |
| **操作系统** | **Windows** | Windows 优先，已在 `windows-latest` CI 持续验证 |
| **Python** | **3.12+** | 运行 MCP 服务端、SQLite 调度队列与本机控制面板 |
| **Node.js** | **22+** | 运行 CLI 桥接驱动及网页 CDP 驱动（依赖内置全局 `WebSocket`） |
| **Git** | **2.38+** | Worktree 隔离快照与三方安全合回（`git merge-tree --write-tree`） |
| **Chrome / Edge** | *(可选)* | 仅使用 `deepseek_web` / `gemini_web` 网页执行者时需要 |

> [!NOTE]
> **100% 本地运行，零第三方中转**：Guanjia 运行在你自己的 Windows 账户下，面板仅监听 `127.0.0.1` 并注入实例级动作密钥，不倒卖 Token、不向任何第三方服务器上传代码。完整安全模型与权限边界详见 [SECURITY.md](SECURITY.md)。

---

<a id="reference"></a>

## 📚 技术参考与排查

<details>
<summary><b>🏗️ 系统架构总览</b></summary>

```mermaid
flowchart LR
    Host["任意 stdio MCP 宿主<br/>Claude Code · Cursor · Codex · Qoder · Antigravity"]
    MCP["Guanjia MCP<br/>8 个公开工具 · 内置指南 · 防递归护栏"]
    Panel["本机控制面板<br/>127.0.0.1:18765"]
    Queue["SQLite 调度队列 &<br/>多账号隔离池"]
    Safe["隔离工作副本<br/>+ 自动验收 & 三方安全合回"]
    Fleet["9 个本地 CLI + 2 个网页执行者<br/>Codex · Antigravity · Qoder · WorkBuddy · ZCode · 妙手 · DeepSeek · Gemini"]

    Host <-->|"stdio MCP"| MCP
    Panel <-->|"loopback HTTP"| Queue
    MCP --> Queue
    Queue --> Safe
    Safe --> Fleet
```

</details>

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
<summary><b>🧪 开发与测试</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

<div align="center">

**[MIT License](LICENSE)** · 献给不想再被限流墙卡住、想让手头所有 AI 订阅协同干活的开发者。

</div>
