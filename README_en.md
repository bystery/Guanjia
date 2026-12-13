<div align="center">

# 🎩 Guanjia (管家)

### Stop babysitting 5 AI coding tabs. Give your main AI agent a real engineering team.

**One universal MCP server that pools the local CLI & web AI subscriptions you already pay for — with isolated multi-account failover, Git worktree sandboxes, automated acceptance gates, and DAG workflows.**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Node.js 18+](https://img.shields.io/badge/Node.js-18%2B-339933?style=for-the-badge&logo=nodedotjs&logoColor=white)](https://nodejs.org/)
[![MCP](https://img.shields.io/badge/Protocol-MCP_stdio-6E56CF?style=for-the-badge)](https://modelcontextprotocol.io/)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D6?style=for-the-badge&logo=windows&logoColor=white)](#requirements)
[![MIT License](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)

**[简体中文](README.md)** · **[English](README_en.md)**

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia Local Control Panel" src="docs/assets/panel-dark.png" width="92%">
</picture>

*Built-in local control panel (`127.0.0.1:18765`) — live concurrency slots, multi-account quota tracking, automatic cooldown & failover across 11 CLI & web executors.*

</div>

---

## 😩 Sound Familiar?

- **You hit a 5-hour or weekly rate limit mid-refactor** — while your other accounts or subscriptions (Codex, Antigravity, Qoder, WorkBuddy, ZCode, CatPaw, DeepSeek, Gemini) sit completely idle.
- **You want 3–4 coding agents running in parallel**, but manually juggling terminals, Git worktrees, and merge conflicts is exhausting — and agents love claiming *"Fixed!"* when tests are still broken.
- **Your best model's context gets burned on grunt work** — codebase searches, repetitive edits, and boilerplate eat your flagship quota before architecture and review even begin.
- **You don't want to abandon your favorite IDE or CLI** just to orchestrate multiple agents.

**Guanjia fixes all four without making you switch tools.**
Plug one standard MCP server into **Claude Code, Codex, Antigravity, Qoder, WorkBuddy, ZCode, Cursor, or any stdio MCP host**. Your main AI stays in the driver's seat as **Tech Lead**, while Guanjia dispatches, isolates, verifies, and merges real work across your entire local AI fleet.

---

## ⚡ 30-Second Quick Start

### 1. Install

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. Add to Any MCP Host

Paste this into your MCP config (Claude Code, Codex, Antigravity, Qoder, WorkBuddy, ZCode, Cursor, etc.):

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "guanjia-mcp"
    }
  }
}
```

### 3. Connect Your Accounts & Go

```bash
guanjia-panel
```

*(Or simply ask your AI in chat: `"Open guanjia_panel"` — the control panel opens at `http://127.0.0.1:18765/`.)*

Connect the CLI or web AI accounts you already have, set your preferred model order and concurrency limits, and start delegating right from your normal chat!

---

## ✨ What You Get

### 🔄 Pool Every Account & Never Stall on Rate Limits
- **Isolated Native Account Pools**: Connect multiple accounts per executor under `~/.guanjia/native-accounts` — zero interference with your desktop app logins.
- **Smart Failover & Load Rotation**: Real-time quota awareness, global & per-account concurrency caps, automatic `NOT_SENT` failover, rate-limit cooldown, instant skip on confirmed auth errors, and `sessionHandoff` when an active session hits a wall.

### 🛡️ Parallel Coding Without Wrecking Your Repo
- **Automatic Sandbox Isolation**: Every CLI write task runs inside an isolated **Git worktree or filtered working copy** (automatically skipping `.env`, keys/certs, `node_modules`, `.git`, and symlinks).
- **Objective Acceptance Before Merge**: Define `expectedArtifacts` and `acceptance` checks (`file_contains`, `file_not_empty`, `reply_non_empty`, `reply_contains`, or real `script` test runs). Changes only merge back to your real `cwd` after passing verification with zero conflicts — otherwise Guanjia preserves a diff for inspection.

### 🔀 One Prompt → Multi-Stage Engineering Team (DAG)
- **Built-in Workflow Engine (`guanjia_workflow`)**: Express parallel & dependent tasks (`tasks` or `stages`, `deps`, `maxParallel` 1–16) with checkpoint resume (`guanjia_workflow_resume`) and clean cancellation (`guanjia_stop`).
- **Role-Ready Prompts**: Ship with built-in MCP prompts for **delegation** (`guanjia_delegate`), **read-only root-cause investigation** (`guanjia_investigate`), and **independent adversarial code review** (`guanjia_review` → `VERDICT: PASS` / `FIX_REQUIRED`).
- **Zero Recursion Loops**: Dispatched workers automatically inherit `GUANJIA_HOOK_ROLE=worker`, hiding all Guanjia tools so sub-agents can never recursively spawn infinite sub-agents.

### 🎛️ Visual Model Priority & Safety Permissions
Rank models per executor, tune reasoning effort & context windows, and choose between **`full`** (autonomous) and **`accept-edits`** (restricted) execution permissions right in the panel:

<div align="center">
  <img alt="Guanjia Model Priority and Permissions Dialog" src="docs/assets/panel-models.png" width="76%">
</div>

---

## 🧩 11 Built-in Executors (Global + China Ecosystem)

Keep every CLI's native tools, sandboxes, and subscription benefits — plus tap into web AI sessions via Chrome/Edge CDP:

| Kind | Executor | Backend ID | Highlights |
| :--- | :--- | :--- | :--- |
| 🖥️ **CLI** | **Codex** | `codex` | Multi-account pool · 5h/weekly quota tracking |
| 🖥️ **CLI** | **Antigravity** | `antigravity` | Multi-account pool · quota & model discovery |
| 🖥️ **CLI** | **Qoder / Qoder CN / QoderWork CN** | `qoder`, `qoder_cn`, `qoderwork_cn` | Multi-account pool · native SDK bridge |
| 🖥️ **CLI** | **WorkBuddy CN / WorkBuddy AI** | `workbuddy`, `workbuddy_ai` | Multi-account pool · structured auth detection |
| 🖥️ **CLI** | **ZCode** | `zcode` | Multi-account pool · app-server bridge |
| 🖥️ **CLI** | **CatPaw (妙手)** | `miaoshou` | Multi-account pool · catalog & quota sync |
| 🌐 **Web** | **DeepSeek Web** | `deepseek_web` | Read/analysis tasks via debug Chrome/Edge (CDP) |
| 🌐 **Web** | **Gemini Web** | `gemini_web` | Read/analysis tasks via debug Chrome/Edge (CDP) |

---

## 🧭 How Does Guanjia Compare?

Developers often ask how Guanjia differs from **T3 Code** or **Magpie**. They operate on **three completely different layers** — and complement each other well:

| | **T3 Code** | **Magpie** | **🎩 Guanjia** |
| :--- | :--- | :--- | :--- |
| **Layer** | Standalone Desktop / Web UI | Local HTTP LLM API Gateway | **Universal MCP Execution & DAG Plane** |
| **Your Workflow** | Switch to a new UI and manage threads by hand | Point tool Base URLs to a local proxy | **Stay in your favorite host** — your AI delegates via MCP |
| **What Gets Pooled** | Human-driven agent threads | HTTP model API quotas & keys | **Full native CLI agents + Web AI sessions** |
| **Write Safety** | Human-managed worktrees & PRs | N/A (stateless API proxy) | **Auto worktree/workcopy + objective acceptance before merge** |
| **Orchestration** | Manual per-thread | Request-level routing | **Declarative multi-stage DAG + resume + anti-recursion** |

```mermaid
flowchart LR
    Host["Your Favorite MCP Host<br/>Claude Code · Codex · Qoder · Antigravity · Cursor"]
    MCP["🎩 Guanjia MCP<br/>8 Tools · Guides · Anti-Recursion"]
    Panel["🎛️ Control Panel<br/>127.0.0.1:18765"]
    Queue["⚡ SQLite Queue &<br/>Isolated Account Pool"]
    Safe["🛡️ Isolated Workcopy<br/>+ Auto Acceptance & Safe Merge"]
    Fleet["🖥️ 9 CLI + 🌐 2 Web Executors<br/>Codex · Antigravity · Qoder · WorkBuddy · ZCode · CatPaw · DeepSeek · Gemini"]

    Host <-->|"stdio MCP"| MCP
    Panel <-->|"loopback HTTP"| Queue
    MCP --> Queue
    Queue --> Safe
    Safe --> Fleet
```

---

## 📋 Requirements

- **OS**: Windows *(Windows-first; CI-tested on `windows-latest`)*
- **Runtime**: Python **3.12+** & Node.js **18+**
- **Optional**: Chrome or Edge with remote debugging enabled *(only needed for Web executors)*

> [!NOTE]
> Guanjia runs locally under your Windows user account and never resells tokens or uploads your code to any third-party Guanjia server. See [SECURITY.md](SECURITY.md) for the exact isolation boundaries, loopback panel authentication, and permission modes.

---

## 📚 Technical Reference

<details>
<summary><b>🔧 8 Public MCP Tools, Resources & Prompts</b></summary>

### Tools
| Tool | Purpose |
| :--- | :--- |
| `guanjia_panel` | Open the local web control panel in your browser and return `panelUrl`. |
| `guanjia_status` | Inspect ready executors, free concurrency slots, and `panelUrl` (`brief` / `full` / `diag`). |
| `guanjia_dispatch` | Dispatch a single async task (isolated workcopy + auto-acceptance + safe merge for CLI writes; supports `readOnly`, `continueFrom`, `sessionHandoff`). |
| `guanjia_workflow` | Run a multi-task DAG (`plan.tasks` or `stages`, `deps`, `maxParallel` 1–16). |
| `guanjia_workflow_resume` | Resume an unfinished DAG workflow by `cwd` or `workflowId`. |
| `guanjia_result` | Read terminal reply, artifacts, acceptance report, and merge status (`E_RUN_NOT_FOUND` / conflict diff path). |
| `guanjia_wait` | Non-destructive bounded wait (`waitSeconds`: 0–300s; timeout returns `terminal=false` without killing the task). |
| `guanjia_stop` | Cancel an in-flight task or pending DAG subtasks. |

### Built-in Protocol Helpers
- **`initialize.instructions`**: Automatically teaches your host agent core dispatch & evidence-based verification rules on connect.
- **`resources`**: `guanjia://guide/strategy`, `guanjia://guide/tools` (live-synced with ready backends), and `ui://guanjia/model-picker.html` (MCP App UI).
- **`prompts`**: `guanjia_delegate`, `guanjia_investigate`, `guanjia_review`.

</details>

<details>
<summary><b>⚙️ Run from Source, Panel Daemon, Autostart & Environment Variables</b></summary>

### Run Directly from Source (without `pip install`)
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

### CLI Utilities
```bash
# Check environment, version, and MCP guides status
python -X utf8 bin/launch_mcp.py --probe

# Start / stop background panel daemon
python -X utf8 bin/launch_mcp.py --panel-start
python -X utf8 bin/launch_mcp.py --panel-stop

# Manage Windows login autostart (HKCU\...\Run)
python -X utf8 bin/launch_mcp.py --autostart on
python -X utf8 bin/launch_mcp.py --autostart status
python -X utf8 bin/launch_mcp.py --autostart off
```

### Environment Variables
| Variable | Default | Description |
| :--- | :--- | :--- |
| `GUANJIA_DATA_DIR` | `~/.guanjia` | SQLite state, isolated account profiles, and logs |
| `GUANJIA_RUNS_ROOT` | `<GUANJIA_DATA_DIR>/runs` | Run outputs and workflow state |
| `GUANJIA_PICKER_PORT` | `18765` | Loopback panel port (pass `--no-panel` to disable) |
| `GUANJIA_ALLOWED_ROOTS` | *(empty)* | Allowed workspace roots (overridden by `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` if present) |
| `GUANJIA_NODE` | `node` on `PATH` | Explicit path to the `node` executable |

### Quick Troubleshooting
- **No dispatchable executors**: Open `guanjia_panel` (`http://127.0.0.1:18765/`) to verify CLI paths, account login status, or debug browser connection.
- **Workspace `cwd` rejected**: Add your project root to `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` (or `GUANJIA_ALLOWED_ROOTS`) and retry.
- **Acceptance failed**: Call `guanjia_result` to inspect `error`, `acceptance.errors`, and `runnerLog`.

</details>

<details>
<summary><b>🧪 Development & Testing</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

## 📄 License

[MIT](LICENSE) — built for developers who want their AI subscriptions working together instead of hitting walls alone.
