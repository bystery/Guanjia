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
  <a href="docs/configuration.md#环境要求"><img alt="Windows" src="https://img.shields.io/badge/Platform-Windows-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-0F172A?style=flat-square&logo=python&logoColor=60A5FA"></a>
  <a href="https://nodejs.org/"><img alt="Node.js 22+" src="https://img.shields.io/badge/Node.js-22%2B-0F172A?style=flat-square&logo=nodedotjs&logoColor=4ADE80"></a>
  <a href="https://git-scm.com/"><img alt="Git 2.38+" src="https://img.shields.io/badge/Git-2.38%2B-0F172A?style=flat-square&logo=git&logoColor=FB923C"></a>
  <a href="https://modelcontextprotocol.io/"><img alt="MCP stdio" src="https://img.shields.io/badge/Protocol-MCP_stdio-0F172A?style=flat-square&color=4F46E5"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-0F172A?style=flat-square&color=059669"></a>
</p>

<p>
  <a href="#action">派工流水线</a> &nbsp;·&nbsp;
  <a href="#quickstart">快速上手</a> &nbsp;·&nbsp;
  <a href="#vs">定位对比</a> &nbsp;·&nbsp;
  <a href="#details">工程细节与文档</a>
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

<a id="action"></a>

## 一次多执行者派工流水线

在平时使用的主力 AI 对话框里发出一句目标：

> *“重构订单折扣引擎并同步改造账单导出服务，跑通测试后做独立对抗审查，给出真实 diff 和测试输出。”*

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.svg">
  <img alt="Guanjia 多执行者派工流水线" src="docs/assets/workflow-zh-dark.svg" width="100%">
</picture>
</div>

---

<a id="quickstart"></a>

## 快速上手

> [!NOTE]
> 需要 **Windows** 环境、**Python 3.12+**、**Node.js 22+**、**Git 2.38+**，以及至少一个本机已安装的官方目标 CLI（使用网页执行者需 Chrome 或 Edge）。

### 方式一：发给你的 AI，一句话全自动部署（推荐）

把下面这段话原样复制，发给你正在使用的任意本地 AI 脚手架（Claude Code / Cursor / Codex / Antigravity / Qoder / WorkBuddy / ZCode），剩下的交给它：

```text
请帮我把 Guanjia（本机多执行者 MCP 编排服务）部署到我这台 Windows 电脑上：
1. 检查环境：Windows + Python 3.12+ / Node.js 22+ / Git 2.38+，然后克隆 https://github.com/bystery/guanjia.git 并执行 python -m pip install .（若不便全局安装，则直接用仓库内的 bin/launch_mcp.py 源码直启）。
2. 把 guanjia 注册到你当前宿主的 stdio MCP 配置，command 优先写 guanjia-mcp.exe 的绝对路径，找不到则写 python -X utf8 <仓库绝对路径>/bin/launch_mcp.py。
3. 显式运行一次 guanjia-first-run（未安装到 PATH 时用 python -X utf8 bin/launch_mcp.py --first-run），让它探测本机已安装的 CLI 并复用我已登录的官方 CLI 账号凭证（只读导入，绝不修改原客户端配置），然后按它返回的 readyToDispatch / needsSetup / advancedAndPanel 三组结果向我汇报：
   1) 当前可直接派工的：列出已就绪的执行者、自动导入的账号与默认推荐模型，提醒我重载 MCP / 新开对话后即可派工，并附一句示例指令；
   2) 当前需要安装或补充登录的：区分「本机尚未安装的 CLI」和「已安装但待登录 / 待拉起调试浏览器的执行者」，并问我要不要顺手帮我安装；
   3) 高级功能 & Web 控制面板：给出 http://127.0.0.1:18765/ 的入口（可用 guanjia_panel 工具或 guanjia-panel 命令打开），简列多账号隔离池轮转容灾、5h/周额度探测、模型优先级与思考档/权限策略、并发槽位上限、guanjia_workflow DAG 编排。
不要堆砌原始 JSON，也不要跳过第 3 步。
```

<details>
<summary>手动安装与配置步骤（备选）</summary>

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
> 若宿主找不到 `guanjia-mcp`（通常因 Python `Scripts` 目录未加入 `PATH` 或使用了虚拟环境），可填写 `guanjia-mcp.exe` 的完整路径，或使用 [进阶配置、运维与排查](docs/configuration.md) 中的「源码直启」配置。

### 3. 在本机面板登录账号并派工

宿主连上 `guanjia-mcp` 后，控制面板自动监听 **`http://127.0.0.1:18765/`**：

- 在主对话中让 AI 调用 **`guanjia_panel`**（自动用默认浏览器打开）；
- 或在终端前台独立运行 `guanjia-panel`（后台常驻与开机自启见 [进阶配置、运维与排查](docs/configuration.md)）。

在面板中登录本机官方 CLI 账号（或点击拉起网页专用调试浏览器）、排好模型优先级与并发上限，回到原聊天窗口即可开始派工。

</details>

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

> 三者架构正交，可以组合使用——详细维度对比与组合方案见 [定位对比详解](docs/comparison.md)。

---

<a id="details"></a>

## 工程细节与文档

- **多账号隔离与容灾**：各执行者凭据独立存于 `~/.guanjia/native-accounts`，不修改本机桌面客户端登录态；支持全局/单号并发上限、限流短冷却自动切号与 `sessionHandoff` 接力。
- **并发写隔离与三方安全合回**：Git 仓库基于实时工作区快照拉起独立 detached Worktree，非 Git 目录使用过滤副本；通过交付物与白名单测试门禁且三方无冲突后串行合回，存在冲突只保留 diff，绝不覆盖本地文件。
- **声明式 DAG 与防递归护栏**：支持 `guanjia_workflow` 依赖编排、`guanjia_workflow_resume` 断点续跑与 `guanjia_stop` 精准取消；子进程自动注入 worker 角色隐藏 Guanjia 工具，阻断递归套娃。
- **100% 本地直连**：无远程中转服务，控制面板仅监听 `127.0.0.1` 并注入实例级动作密钥。

### 二级文档目录

| 文档 | 内容 |
| :--- | :--- |
| [**内置执行者清单**](docs/executors.md) | 6 款本地官方 CLI（9 个国际/国内/工作版后端）与 2 个网页只读执行者的详细能力、模型优先级与权限说明 |
| [**系统架构与安全机制**](docs/architecture.md) | 架构总览图、Worktree / 非 Git 过滤规则、客观验收门禁（`shell=False`）、三方合回与防递归设计 |
| [**MCP 工具与 Prompt 手册**](docs/mcp-reference.md) | 8 个公开 MCP 工具、内置 Resources 与 3 套标准 Prompts（`delegate` / `investigate` / `review`） |
| [**进阶配置、运维与排查**](docs/configuration.md) | 环境要求、源码直启、后台面板守护、Windows 开机自启、环境变量、常见问题排查与开发测试 |
| [**定位对比详解**](docs/comparison.md) | 与 T3 Code、Magpie、原生 Subagents 的 6 维对比表及正交组合用法 |

---

<div align="center">

**[MIT License](LICENSE)** &nbsp;·&nbsp; **[Security Policy](SECURITY.md)** &nbsp;·&nbsp; Local Multi-Executor MCP Orchestration Plane

</div>
