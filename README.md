<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="Guanjia — Local Multi-Executor MCP Orchestration Plane" src="docs/assets/hero-dark.svg" width="100%">
</picture>

<br/>

### 一句话让便宜模型干粗活，让强模型做验收。

<p>
  <a href="#install">一句话配置</a> &nbsp;·&nbsp;
  <a href="#action">怎么用</a> &nbsp;·&nbsp;
  <a href="#panel">多账号池面板</a> &nbsp;·&nbsp;
  <a href="#vs">定位对比</a> &nbsp;·&nbsp;
  <a href="#details">文档</a>
</p>

<p>
  <a href="docs/configuration.md#环境要求"><img alt="Windows" src="https://img.shields.io/badge/Platform-Windows-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-0F172A?style=flat-square&logo=python&logoColor=60A5FA"></a>
  <a href="https://nodejs.org/"><img alt="Node.js 22+" src="https://img.shields.io/badge/Node.js-22%2B-0F172A?style=flat-square&logo=nodedotjs&logoColor=4ADE80"></a>
  <a href="https://git-scm.com/"><img alt="Git 2.38+" src="https://img.shields.io/badge/Git-2.38%2B-0F172A?style=flat-square&logo=git&logoColor=FB923C"></a>
  <a href="https://modelcontextprotocol.io/"><img alt="MCP stdio" src="https://img.shields.io/badge/Protocol-MCP_stdio-0F172A?style=flat-square&color=4F46E5"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-0F172A?style=flat-square&color=059669"></a>
</p>

</div>

---

<a id="install"></a>

## 一句话配置

```text
帮我把 https://github.com/bystery/Guanjia 部署到这台电脑并接入你当前的 MCP，克隆后严格按仓库里的 docs/ai-setup.md 执行，完成后告诉我现在能直接派哪些 AI 干活。
```

<details>
<summary>手动安装</summary>

### 1. 安装

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. 注册到任意 stdio MCP 宿主

将以下配置加入 **Claude Code / Cursor / Codex / Antigravity / Qoder / WorkBuddy / ZCode** 等客户端：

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
> 若找不到 `guanjia-mcp`（通常因 Python `Scripts` 目录未加入 `PATH` 或使用了虚拟环境），可填写 `guanjia-mcp.exe` 的完整路径，或使用 [进阶配置、运维与排查](docs/configuration.md) 中的「源码直启」配置。

### 3. 打开控制面板

宿主连上 `guanjia-mcp` 后，控制面板监听 **`http://127.0.0.1:18765/`**：

- 在主对话中让 AI 调用 **`guanjia_panel`**（自动用默认浏览器打开）；
- 或在终端独立运行 `guanjia-panel`（后台常驻与开机自启见 [进阶配置、运维与排查](docs/configuration.md)）。

</details>

---

<a id="action"></a>

## 怎么用？

> *“我要重构这个模块，让 antigravity 来规划，qoder 来实现，最后 codex 验收。”*

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.svg">
  <img alt="Guanjia 规划-实现-验收全自动流水线" src="docs/assets/workflow-zh-dark.svg" width="100%">
</picture>
</div>

---

<a id="panel"></a>

## 自由配置模型、账号与思考强度

对话里只管一句话派工，模型优先级、思考强度、与管家开关全能在独立面板看到；把多个账号放进池子，系统自动选号、限流自动换号、并发自动排队，不污染对话

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia 本机控制面板" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>多账号池自动选号 · 限流自动切号 · 实时查看剩余额度 · 自由调节模型优先级与思考强度。</sub>

</div>

---

<a id="vs"></a>

## 定位对比：与 T3 Code、Magpie、原生 Subagents

[T3 Code](https://github.com/pingdotgg/t3code) 侧重多 Agent 会话管理，[Magpie](https://github.com/yetone/magpie) 侧重 API 代理，原生 Subagents 依赖宿主运行环境。

**Guanjia** 无需更换现有 AI 编程工具，支持多账号调度、Worktree 隔离、自动测试与代码合并。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-zh-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia 架构对比" src="docs/assets/compare-zh-dark.svg" width="100%">
</picture>
</div>

> 三者架构正交，可以组合使用——详细对比见 [定位对比详解](docs/comparison.md)。

---

<a id="details"></a>

## 核心特性与文档

- **一句话自动配置**：复制一句话发给主力 AI 自动装好并接入，省去手写配置。
- **自动开工作树，全自动省心**：改代码全程在独立工作树里完成并自动跑测，通过且无冲突才合回；有冲突只留 diff，不覆盖你的本地文件，不用自己盯着看。
- **多账号池自动选号**：把多个账号放进池子，按并发与剩余额度自动分配，限流自动切下一个号顶上。
- **复杂任务自动编排 DAG**：多步骤依赖任务自动拆解并行执行，支持断点续跑与随时取消。

### 更多文档

| 文档 | 内容 |
| :--- | :--- |
| [**内置执行者清单**](docs/executors.md) | 已支持工具清单、模型优先级与权限说明 |
| [**系统架构与安全机制**](docs/architecture.md) | 架构总览、工作树隔离、自动验收与三方安全合回 |
| [**MCP 工具与 Prompt 手册**](docs/mcp-reference.md) | 公开 MCP 工具、内置 Resources 与标准 Prompts |
| [**进阶配置、运维与排查**](docs/configuration.md) | 环境要求、源码直启、后台面板守护、开机自启与常见问题排查 |
| [**定位对比详解**](docs/comparison.md) | 与 T3 Code、Magpie、原生 Subagents 的 6 维对比表及组合用法 |

---

<div align="center">

**[MIT License](LICENSE)** &nbsp;·&nbsp; **[Security Policy](SECURITY.md)** &nbsp;·&nbsp; Local Multi-Executor MCP Orchestration Plane

</div>
