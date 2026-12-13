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
  <a href="#requirements"><img alt="Windows" src="https://img.shields.io/badge/Platform-Windows-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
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
  <a href="#quickstart">Quick Start</a> &nbsp;·&nbsp;
  <a href="#executors">Executors</a> &nbsp;·&nbsp;
  <a href="#action">Execution Pipeline</a> &nbsp;·&nbsp;
  <a href="#capabilities">Core Mechanics</a> &nbsp;·&nbsp;
  <a href="#vs">Positioning</a> &nbsp;·&nbsp;
  <a href="#reference">Reference</a>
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
> If your host cannot find `guanjia-mcp` (commonly when Python's `Scripts` directory isn't on `PATH` or inside a virtualenv), specify the full path to `guanjia-mcp.exe` or use the direct source-checkout config in [Technical Reference](#reference).

### 3. Connect Accounts in the Local Panel & Dispatch

Once your host connects to `guanjia-mcp`, the control panel starts automatically on **`http://127.0.0.1:18765/`**:

- Ask your AI in chat to call **`guanjia_panel`** (opens in your default browser);
- Or run `guanjia-panel` standalone in a terminal *(see [Technical Reference](#reference) for background daemon mode and autostart)*.

Sign in to your local official CLI accounts (or launch the dedicated debug browser for web AIs), order your preferred models and concurrency limits, and delegate straight from your usual chat.

---

<a id="executors"></a>

## Built-in Executors

- **Commander (MCP Host)**: Any stdio MCP client — **Claude Code, Cursor, Codex, Antigravity, Qoder, WorkBuddy, ZCode**, etc.
- **Executors (Local Worker Backends)**: **6 local official CLI families (9 regional/edition backends) + 2 read-only web executors**.

| Kind | Product | Backend ID | Highlights |
| :--- | :--- | :--- | :--- |
| **CLI** | **Codex** | `codex` | Isolated multi-account pool · 5h/weekly quota probes · native `app-server` sessions |
| **CLI** | **Antigravity** | `antigravity` | Isolated multi-account pool · quota & model discovery · ACP managed sessions |
| **CLI** | **Qoder** *(Global / CN / Work)* | `qoder`, `qoder_cn`, `qoderwork_cn` | Isolated multi-account pool · native SDK bridge · effort & context window controls |
| **CLI** | **WorkBuddy** *(CN / AI)* | `workbuddy`, `workbuddy_ai` | Isolated multi-account pool · structured auth & failover · effort & context controls |
| **CLI** | **ZCode** | `zcode` | Isolated multi-account pool · app-server bridge · BigModel & Z.ai dual login |
| **CLI** | **CatPaw (妙手)** | `miaoshou` | Isolated multi-account pool · native catalog & quota sync |
| **Web** | **DeepSeek Web** | `deepseek_web` | Dedicated CDP browser launch · read-only analysis & review · anti-resend journal |
| **Web** | **Gemini Web** | `gemini_web` | Dedicated CDP browser launch · read-only analysis & review · anti-resend journal |

---

<a id="action"></a>

## Multi-Executor Dispatch Pipeline

Stay in your existing coding agent chat and send one prompt:

> *"Refactor the pricing discount engine and update the billing export service in parallel, run tests + independent review, and return real diff & test output."*

Guanjia executes the dependency DAG locally: two CLI workers edit independent modules in isolated worktrees and run their unit tests while a read-only web executor maps edge cases in parallel; after both write copies pass acceptance and merge cleanly, a fresh downstream worker performs an independent adversarial review before reporting back to your main chat.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-en-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-en-light.png">
  <img alt="Guanjia Multi-Executor DAG Execution Pipeline" src="docs/assets/workflow-en-dark.png" width="100%">
</picture>
</div>

<br/>

- **Rate-limit failover**: Rate-limited accounts enter a brief cooldown while the queue routes to the next healthy account — or transfers an active conversation via `sessionHandoff`.
- **Cancel & resume**: Call `guanjia_stop` to cancel in-flight or queued runs, or `guanjia_workflow_resume` to pick up an unfinished DAG by `cwd` or `workflowId`.

---

<a id="capabilities"></a>

## Core Mechanics & Engineering Highlights

### Isolated Multi-Account Pools & Load Balancing
- **Isolated Account Profiles**: Connect multiple accounts per executor under `~/.guanjia/native-accounts` without altering your desktop app login state.
- **Resilient Scheduling**: Global and per-account concurrency caps, utilization/idle-based routing, automatic `NOT_SENT` failover, rate-limit cooldown, instant skip on confirmed auth failures, and `sessionHandoff`.

### Parallel Write Isolation, Acceptance Gates & 3-Way Safe Merge
- **Git Repositories**: Snapshots your live workspace (including uncommitted edits) into a baseline commit and runs writes in detached **Git worktrees** in parallel (respecting `.gitignore` and excluding `.butler-workflow*`).
- **Non-Git Directories**: Runs in a **filtered working copy** (skipping `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `id_rsa*`, `node_modules`, `.venv`, build output dirs, symlinks, and Windows junctions) backed by a temporary bare Git object store for 3-way conflict detection.
- **Objective Acceptance Gates**: Define `expectedArtifacts` and `acceptance` checks (`file_contains`, `file_not_empty`, `reply_non_empty`, `reply_contains`, or allowlisted `python`/`node` test scripts executed with `shell=False`). Changes merge serially via `git merge-tree --write-tree` only after passing with zero conflicts; conflicts preserve `task.diff` / `conflict.diff` and never overwrite local files.

### Declarative DAG Engine, Anti-Recursion Guard & 100% Local Execution
- **DAG Workflows (`guanjia_workflow`)**: Express parallel and dependent tasks (`tasks` or `stages`, `deps`, `maxParallel` 1–16) with checkpoint resume (`guanjia_workflow_resume`) and cancellation (`guanjia_stop`).
- **3 Built-in MCP Prompts**:
  - `guanjia_delegate`: break down, dispatch, and verify a goal end-to-end;
  - `guanjia_investigate`: read-only root-cause investigation with `file:line` call chains;
  - `guanjia_review`: independent adversarial review outputting `VERDICT: PASS` or `VERDICT: FIX_REQUIRED` with `file:line` evidence.
- **Local-Only & Anti-Recursion**: 100% local process orchestration with zero relay servers; the control panel binds strictly to `127.0.0.1` with a per-instance action key; every worker subprocess inherits `GUANJIA_HOOK_ROLE=worker`, hiding all Guanjia MCP tools to prevent recursive loops.

### Visual Model Priority & Execution Permissions
Reorder model priority per executor with `↑` / `↓`, tune reasoning effort and context window, and switch between **`full`** and **`accept-edits`** right from the panel:

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-models.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-models-light.png">
  <img alt="Guanjia Model Priority and Permissions Dialog" src="docs/assets/panel-models.png" width="76%">
</picture>
</div>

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

<br/>

| | T3 Code | Magpie | Guanjia (管家) |
| :--- | :--- | :--- | :--- |
| **Role** | Multi-thread agent UI | Local HTTP API proxy | **Cross-CLI / multi-account MCP orchestrator** |
| **Who Plans & Verifies?** | **You** manage threads & approvals | Single tool on one thread | **Your main AI** splits, dispatches & verifies |
| **Switch Your IDE/CLI?** | Yes (move to T3 Code UI) | No (change Base URL) | **No** (add 1 stdio MCP entry) |
| **What Gets Scheduled?** | Human-driven agent threads | Model HTTP API quotas | **Local official CLI toolchains + read-only Web AIs** |
| **Parallel Write Safety** | Human-managed branches/merges | N/A (HTTP forwarding only) | **Dirty-tree snapshot + test gate + 3-way merge** |
| **Multi-Stage & Guardrails** | Manual thread by thread | None | **Declarative DAG · resume · anti-recursion guard** |

> [!TIP]
> **They compose cleanly**: Attach Guanjia MCP to your main agent inside **T3 Code** to fan out multi-account parallel workers from a single thread, or pair **Magpie** (keeping your flagship agent fueled) with Guanjia (offloading parallel edits, codebase investigation, and independent reviews to your other local official CLIs).

---

<a id="requirements"></a>

## Requirements

| Dependency | Minimum Version | Purpose |
| :--- | :--- | :--- |
| **OS** | **Windows** | CI-verified on `windows-latest` |
| **Python** | **3.12+** | Runs the MCP server, SQLite queue scheduler, and local panel |
| **Node.js** | **22+** | Runs CLI bridges and the web CDP driver (uses native global `WebSocket`) |
| **Git** | **2.38+** | Worktree isolation snapshots and 3-way safe merge (`git merge-tree --write-tree`) |
| **Chrome / Edge** | *(Optional)* | Needed for `deepseek_web` / `gemini_web` executors |

---

<a id="reference"></a>

## Technical Reference

<details>
<summary><b>Architecture Overview</b></summary>

<br/>
<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/arch-en-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/arch-en-light.png">
  <img alt="Guanjia System Architecture Overview" src="docs/assets/arch-en-dark.png" width="100%">
</picture>
</div>

</details>

<details>
<summary><b>8 Public MCP Tools, Resources & Prompts</b></summary>

### Public Tools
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
<summary><b>Run from Source, Panel Daemon, Autostart & Environment Variables</b></summary>

### Option 2: Run Directly from Source (without `pip install`)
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

### Source-Checkout CLI Utilities (run from the cloned repo root)
```bash
# Check environment, version, and MCP guides status
python -X utf8 bin/launch_mcp.py --probe

# Start / stop background panel daemon (keeps running after closing terminal)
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
| `GUANJIA_PICKER_PORT` | `18765` | Loopback panel port (pass `guanjia-mcp --no-panel` to disable) |
| `GUANJIA_ALLOWED_ROOTS` | *(empty)* | Allowed workspace roots (overridden by `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` if present) |
| `GUANJIA_NODE` | `node` on `PATH` | Explicit path to the `node` executable |

### Quick Troubleshooting
- **No dispatchable executors**: Open `guanjia_panel` (`http://127.0.0.1:18765/`) to verify CLI paths, account login status, Node.js 22+, or debug browser connection.
- **Workspace `cwd` rejected**: Add your project root to `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` (or `GUANJIA_ALLOWED_ROOTS`) and retry.
- **Acceptance failed**: Call `guanjia_result` to inspect `error`, `acceptance.errors`, and `runnerLog`.

</details>

<details>
<summary><b>Development & Testing</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

<div align="center">

**[MIT License](LICENSE)** &nbsp;·&nbsp; **[Security Policy](SECURITY.md)** &nbsp;·&nbsp; Local Multi-Executor MCP Orchestration Plane

</div>
