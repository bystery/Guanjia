<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="Guanjia — Local Multi-Executor MCP Orchestration Plane" src="docs/assets/hero-dark.svg" width="100%">
</picture>

<br/>

### Chat with one main AI. Let it orchestrate your local official CLIs and web AI subscriptions in parallel via MCP.

**Don't switch IDEs. Don't juggle terminals. Don't stall on single-account rate limits.**<br/>
Add one standard stdio MCP server to your existing coding agent — your main AI splits work, dispatches across locally installed official CLIs and web AIs, rotates isolated multi-account pools, isolates writes in worktrees, and merges back only after objective tests pass with zero conflicts.

<p>
  <a href="docs/en/configuration.md#requirements"><img alt="Windows" src="https://img.shields.io/badge/Platform-Windows-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-0F172A?style=flat-square&logo=python&logoColor=60A5FA"></a>
  <a href="https://nodejs.org/"><img alt="Node.js 22+" src="https://img.shields.io/badge/Node.js-22%2B-0F172A?style=flat-square&logo=nodedotjs&logoColor=4ADE80"></a>
  <a href="https://git-scm.com/"><img alt="Git 2.38+" src="https://img.shields.io/badge/Git-2.38%2B-0F172A?style=flat-square&logo=git&logoColor=FB923C"></a>
  <a href="https://modelcontextprotocol.io/"><img alt="MCP stdio" src="https://img.shields.io/badge/Protocol-MCP_stdio-0F172A?style=flat-square&color=4F46E5"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-0F172A?style=flat-square&color=059669"></a>
</p>

<p>
  <a href="README.md">简体中文</a> &nbsp;·&nbsp; <b>English</b>
</p>

<p>
  <a href="#action">Pipeline</a> &nbsp;·&nbsp;
  <a href="#quickstart">Quick Start</a> &nbsp;·&nbsp;
  <a href="#vs">Positioning</a> &nbsp;·&nbsp;
  <a href="#details">Details &amp; Docs</a>
</p>

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia Local Control Panel" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>Built-in local control panel (<code>127.0.0.1:18765</code>) — isolated multi-account pools, live concurrency slots, on-demand 5h/weekly quota probes, rate-limit cooldowns, and model priority ordering.</sub>

</div>

---

<a id="action"></a>

## Multi-Executor Dispatch Pipeline

Stay in your existing coding agent chat and send one prompt:

> *"Refactor the pricing discount engine and update the billing export service in parallel, run tests + independent review, and return real diff & test output."*

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-en-light.svg">
  <img alt="Guanjia Multi-Executor Dispatch Pipeline" src="docs/assets/workflow-en-dark.svg" width="100%">
</picture>
</div>

---

<a id="quickstart"></a>

## Quick Start

> [!NOTE]
> Requires **Windows**, **Python 3.12+**, **Node.js 22+**, **Git 2.38+**, and at least one locally installed official target CLI (web executors also require Chrome or Edge).

### 1. Install

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. Register in Any stdio MCP Host

Add this entry to your MCP client config (**Claude Code, Cursor, Codex, Antigravity, Qoder, WorkBuddy, ZCode**, etc.):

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
> If your host cannot find `guanjia-mcp` (commonly when Python's `Scripts` directory isn't on `PATH` or inside a virtualenv), specify the full path to `guanjia-mcp.exe` or use the direct source-checkout config in [Configuration & Operations](docs/en/configuration.md).

### 3. Connect Accounts in the Local Panel & Dispatch

Once your host connects to `guanjia-mcp`, the control panel starts automatically on **`http://127.0.0.1:18765/`**:

- Ask your AI in chat to call **`guanjia_panel`** (opens in your default browser);
- Or run `guanjia-panel` standalone in a terminal *(see [Configuration & Operations](docs/en/configuration.md) for background daemon mode and autostart)*.

Sign in to your local official CLI accounts (or launch the dedicated debug browser for web AIs), order your preferred models and concurrency limits, and delegate straight from your usual chat.

---

<a id="vs"></a>

## Architecture Positioning: vs T3 Code, Magpie & Native Subagents

[T3 Code](https://github.com/pingdotgg/t3code) is a multi-thread agent client, [Magpie](https://github.com/yetone/magpie) is a local HTTP API proxy, and native subagents stay tied to a single vendor's quota and model family. **Guanjia (管家)** sits at the MCP orchestration layer — leaving your IDE/CLI untouched while letting your main AI dispatch across local official CLIs and multi-account pools.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-en-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia Architecture Comparison" src="docs/assets/compare-en-dark.svg" width="100%">
</picture>
</div>

> They are orthogonal and compose cleanly — see the full feature matrix and pairing patterns in [Positioning Details](docs/en/comparison.md).

---

<a id="details"></a>

## Engineering Details & Documentation

- **Isolated Multi-Account Pools & Failover**: Account credentials live under `~/.guanjia/native-accounts` without touching your desktop app logins; supports global/per-account concurrency limits, automatic rate-limit cooldown failover, and `sessionHandoff`.
- **Parallel Write Isolation & 3-Way Safe Merge**: Git repos run parallel edits in detached worktrees snapshotted from your live workspace, while non-Git dirs use filtered working copies; changes merge serially only after objective test gates pass with zero conflicts, preserving diffs without overwriting local files on conflict.
- **Declarative DAG & Anti-Recursion Guard**: Supports `guanjia_workflow` dependency DAGs, checkpoint resume (`guanjia_workflow_resume`), and targeted cancellation (`guanjia_stop`); every worker subprocess inherits a worker role that hides Guanjia tools to prevent recursive loops.
- **100% Local Execution**: Zero remote relay servers; the local control panel binds strictly to `127.0.0.1` with a per-instance action key.

### Documentation

| Guide | Topics |
| :--- | :--- |
| [**Built-in Executors**](docs/en/executors.md) | 6 local official CLI families (9 backends) + 2 read-only web executors, model priority & execution permissions |
| [**Architecture & Safety**](docs/en/architecture.md) | System architecture diagram, worktree & non-Git filtering rules, `shell=False` acceptance gates, 3-way merge & anti-recursion |
| [**MCP Tools & Prompts**](docs/en/mcp-reference.md) | 8 public MCP tools, built-in resources, and 3 standard prompts (`delegate` / `investigate` / `review`) |
| [**Configuration & Operations**](docs/en/configuration.md) | Requirements, run from source, background panel daemon, Windows autostart, environment variables, troubleshooting & testing |
| [**Positioning Details**](docs/en/comparison.md) | Full 6-dimension matrix vs T3 Code, Magpie, and native subagents, plus composition patterns |

---

<div align="center">

**[MIT License](LICENSE)** &nbsp;·&nbsp; **[Security Policy](SECURITY.md)** &nbsp;·&nbsp; Local Multi-Executor MCP Orchestration Plane

</div>
