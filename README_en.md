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
  <a href="#requirements"><img alt="Windows Only" src="https://img.shields.io/badge/Platform-Windows_Only-0F172A?style=flat-square&logo=windows&logoColor=38BDF8"></a>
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
  <a href="#vs">Architecture Positioning</a> &nbsp;·&nbsp;
  <a href="#why">Core Mechanics</a> &nbsp;·&nbsp;
  <a href="#action">Execution Pipeline</a> &nbsp;·&nbsp;
  <a href="#quickstart">Quick Start</a> &nbsp;·&nbsp;
  <a href="#executors">Executors</a> &nbsp;·&nbsp;
  <a href="#reference">Reference</a>
</p>

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia Local Control Panel" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>Built-in local control panel (<code>127.0.0.1:18765</code>, Chinese UI) — isolated multi-account pools, live concurrency slots, on-demand 5h/weekly quota probes, rate-limit cooldowns, and model priority ordering.</sub>

</div>

---

<a id="vs"></a>

## How Is Guanjia Different from T3 Code, Magpie & Native Subagents?

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-en-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia Architecture Comparison" src="docs/assets/compare-en-dark.svg" width="100%">
</picture>
</div>

<br/>

Suppose your primary coding agent is **Claude Code** (or Cursor), and you also have **Codex, Qoder, and DeepSeek** on your machine. Each tool operates at a different layer:

- **[T3 Code](https://github.com/pingdotgg/t3code)** *(Multi-thread client)*: Gives you a dedicated desktop/web/mobile UI where **you** manually split tasks, run parallel agent threads, review approvals, and manage branches.
- **[Magpie](https://github.com/yetone/magpie)** *(Local API proxy)*: Aggregates multiple subscriptions behind one local HTTP gateway for a **single** coding tool. It solves quota continuity for one agent, not cross-CLI task delegation or concurrent code merging.
- **Native Subagents** *(e.g. built-in subagents in Claude Code / Codex)*: Typically share the same vendor's model family and account quota, rather than fanning tasks out across other vendors' official local CLIs or multi-account pools.
- **Guanjia (管家)** *(Local MCP orchestration plane)*: Keeps your existing IDE/CLI untouched via one stdio MCP entry. Your main AI acts as Tech Lead, delegating parallel subtasks across locally installed official CLIs and web AIs, isolating writes in workcopies, and 3-way merging back only after objective checks pass.

| | T3 Code | Magpie | Guanjia (管家) |
| :--- | :--- | :--- | :--- |
| **Role** | Multi-thread agent UI | Local HTTP API proxy | **Cross-CLI / multi-account MCP orchestrator** |
| **Who Plans & Verifies?** | **You** manage threads & approvals | Single tool on one thread | **Your main AI** splits, dispatches & verifies |
| **Switch Your IDE/CLI?** | Yes (move to T3 Code UI) | No (change Base URL) | **No** (add 1 stdio MCP entry) |
| **What Gets Scheduled?** | Human-driven agent threads | Model HTTP API quotas | **Local official CLI toolchains + read-only Web AIs** |
| **Parallel Write Safety** | Human-managed branches/merges | N/A (HTTP forwarding only) | **Dirty-tree snapshot + test gate + 3-way merge** |
| **Multi-Stage & Guardrails** | Manual thread by thread | None | **Declarative DAG · resume · anti-recursion guard** |

> [!TIP]
> **They compose cleanly:**
> - Like **T3 Code's** desktop/mobile approval experience? Attach Guanjia MCP to your main agent inside T3 Code so a single thread can fan out parallel multi-account workers underneath.
> - Already using **Magpie** to keep your flagship agent powered? Let Magpie keep your main AI fueled while Guanjia offloads parallel edits, codebase investigation, and adversarial reviews to your other local official CLIs.

---

<a id="why"></a>

## Core Problems Solved

| Pain Point | Guanjia's Mechanism |
| :--- | :--- |
| **Hitting a 5h / weekly rate limit mid-refactor** while other subscriptions and backup accounts sit idle | **Isolated Multi-Account Pool & Failover**: Credentials stay isolated under `~/.guanjia/native-accounts`; tasks balance by utilization and idle slots, rate-limited accounts cool down briefly, confirmed auth failures skip immediately, and stalled sessions continue via `sessionHandoff`. |
| **Parallel edits overwriting each other** or manually managing worktrees and merge conflicts | **Dirty-Tree Snapshot + Write Isolation + 3-Way Safe Merge**: Snapshots even uncommitted WIP into detached Git worktrees in parallel; serially merges back only when acceptance passes with zero conflicts (otherwise `task.diff` / `conflict.diff` are preserved and local files are never clobbered). |
| **Sub-agents reporting *"Fixed!"*** without actually running tests or verifying outputs | **Objective Acceptance Gates**: Enforce `expectedArtifacts` and `acceptance` checks (file assertions, reply checks, or allowlisted `python`/`node` test scripts executed with `shell=False`) before any diff touches your repo. |
| **Flagship context getting burned on grunt work** before architecture and review finish | **Separate Planning from Execution**: Offload codebase search, parallel edits, and adversarial reviews so your main chat only ingests verified diffs, test outputs, and structured verdicts. |
| **Multi-agent tools breaking desktop logins** or spawning recursive sub-agent loops | **Profile Isolation & Anti-Recursion Guard**: Isolated profiles never touch your desktop client login state; every worker process inherits `GUANJIA_HOOK_ROLE=worker`, hiding all Guanjia MCP tools and preventing recursion. |

---

<a id="action"></a>

## Multi-Executor Dispatch Pipeline

Stay in your existing **Claude Code / Cursor / Codex / Antigravity / Qoder** chat and send one prompt:

> *"Refactor the checkout module, add unit tests, run an independent adversarial review, and report back with the real test output and diff."*

How Guanjia orchestrates the DAG locally *(schematic)*:

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-en-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-en-light.png">
  <img alt="Guanjia Multi-Executor DAG Execution Pipeline" src="docs/assets/workflow-en-dark.png" width="100%">
</picture>
</div>

<br/>

- **Rate-limited mid-run?** The affected account cools down briefly while the queue routes to the next healthy account — or transfers an active conversation via `sessionHandoff`.
- **Need to cancel or recover after disconnect?** Call `guanjia_stop` to cancel in-flight/queued runs, or `guanjia_workflow_resume` to pick up an unfinished DAG by `cwd` or `workflowId`.

---

<a id="quickstart"></a>

## Quick Start

> [!NOTE]
> **Prerequisites**: Currently **Windows only**. Requires **Python 3.12+**, **Node.js 22+**, **Git 2.38+**, and at least one locally installed official target CLI (e.g. Codex, Qoder; web executors also require Chrome or Edge).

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
> On Windows, if your host cannot find `guanjia-mcp` (commonly when Python's `Scripts` directory isn't on `PATH` or inside a virtualenv), specify the full path to `guanjia-mcp.exe` or use the direct source-checkout config in [Technical Reference](#reference).

### 3. Connect Accounts in the Local Panel & Dispatch

Once your host connects to `guanjia-mcp`, the control panel starts automatically on **`http://127.0.0.1:18765/`**:

- Ask your AI in chat to call **`guanjia_panel`** (opens in your default browser);
- Or run `guanjia-panel` standalone in a terminal *(foreground process; see [Technical Reference](#reference) for background daemon mode)*.

Sign in to your local official CLI accounts (or click to launch the dedicated debug browser for web AIs), order your preferred models and concurrency limits, and delegate straight from your usual chat.

---

<a id="executors"></a>

## Built-in Executors

> **Two distinct roles:**
> - **Commander (MCP Host)**: Any stdio MCP client — **Claude Code, Cursor, Codex, Antigravity, Qoder, WorkBuddy, ZCode**, etc.
> - **Executors (Local Worker Backends)**: **6 local official CLI families (9 regional/edition backends) + 2 read-only web executors** below. *Note: Claude Code CLI is currently used as an MCP host rather than a built-in worker executor.*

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

<a id="capabilities"></a>

## Engineering Details

### Isolated Multi-Account Pools & Load Balancing
- **Isolated Account Profiles**: Connect multiple accounts per executor under `~/.guanjia/native-accounts` without altering your desktop app login state.
- **Resilient Scheduling**: Global and per-account concurrency caps, utilization/idle-based routing, automatic `NOT_SENT` failover, rate-limit cooldown, instant skip on confirmed auth failures, and `sessionHandoff`.

### Parallel Write Isolation & 3-Way Safe Merge
- **Git Repositories**: Snapshots your live workspace (including uncommitted edits) into a baseline commit and executes writes in a detached **Git worktree** (respecting `.gitignore` and excluding `.butler-workflow*`).
- **Non-Git Directories**: Runs in a **filtered working copy** (skipping `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `id_rsa*`, `node_modules`, `.venv`, build output dirs, symlinks, and Windows junctions) backed by a temporary bare Git object store for 3-way conflict detection.
- **Objective Acceptance Gates**: Define `expectedArtifacts` and `acceptance` checks (`file_contains`, `file_not_empty`, `reply_non_empty`, `reply_contains`, or allowlisted `script` runs with `shell=False`). Changes merge serially via `git merge-tree --write-tree` only after passing with zero conflicts; conflicts preserve `task.diff` / `conflict.diff`.

### Declarative DAG Engine & 3 Role Prompts
- **DAG Workflows (`guanjia_workflow`)**: Express parallel and dependent tasks (`tasks` or `stages`, `deps`, `maxParallel` 1–16) with checkpoint resume (`guanjia_workflow_resume`) and cancellation (`guanjia_stop`).
- **Built-in MCP Prompts**:
  - `guanjia_delegate`: break down, dispatch, and verify a goal end-to-end;
  - `guanjia_investigate`: read-only root-cause investigation with `file:line` call chains;
  - `guanjia_review`: independent adversarial review outputting `VERDICT: PASS` or `VERDICT: FIX_REQUIRED` with `file:line` evidence.

### Visual Model Priority & Execution Permissions
Reorder model priority per executor with `↑` / `↓`, tune reasoning effort and context window *(where supported)*, and switch between **`full`** *(default autonomous)* and **`accept-edits`** *(enforced per each CLI's native permission policy)* right from the panel:

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-models.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-models-light.png">
  <img alt="Guanjia Model Priority and Permissions Dialog" src="docs/assets/panel-models.png" width="76%">
</picture>
</div>

---

<a id="requirements"></a>

## Requirements & Security Boundaries

| Dependency | Minimum Version | Purpose |
| :--- | :--- | :--- |
| **OS** | **Windows only** | CI-verified on `windows-latest`; macOS / Linux are not currently supported |
| **Python** | **3.12+** | Runs the MCP server, SQLite queue scheduler, and local panel |
| **Node.js** | **22+** | Runs CLI bridges and the web CDP driver (uses native global `WebSocket`) |
| **Git** | **2.38+** | Worktree isolation snapshots and 3-way safe merge (`git merge-tree --write-tree`) |
| **Chrome / Edge** | *(Optional)* | Only needed for `deepseek_web` / `gemini_web` executors |

> [!IMPORTANT]
> **Local Execution & Security Boundaries (see [SECURITY.md](SECURITY.md)):**
> - **100% Local Process Orchestration**: Directly invokes your locally installed official CLIs and dedicated browser profile with zero relay servers; the panel binds strictly to `127.0.0.1` with a per-instance action key.
> - **File Isolation ≠ OS Sandbox**: Git worktrees and filtered copies isolate task working files, not OS permissions — worker subprocesses still run under your Windows user account. Default execution permission is `full`; switch per executor to `accept-edits` in the panel when stricter restrictions are desired.
> - **Upstream Terms**: Multi-account rotation and CDP browser automation depend on upstream client and site behavior; please ensure your usage complies with each provider's Terms of Service.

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

**[MIT License](LICENSE)** · Local Multi-Executor MCP Orchestration Plane for Windows

</div>
