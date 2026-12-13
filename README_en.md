<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="Guanjia — Local Multi-Executor MCP Orchestration Plane" src="docs/assets/hero-dark.svg" width="100%">
</picture>

<br/>

### Chat with one main AI. Let it command a parallel local crew of every other AI subscription on your machine.

**Don't switch IDEs. Don't juggle terminals. Don't stall on rate limits.**<br/>
One standard stdio MCP server turns your favorite coding agent into a Tech Lead — dispatching work across your local CLI and web AI subscriptions in parallel, rotating isolated multi-account pools, sandboxing writes in worktrees, and merging back only after objective tests pass.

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
  <a href="#vs">vs T3 Code &amp; Magpie</a> &nbsp;·&nbsp;
  <a href="#why">Why Guanjia</a> &nbsp;·&nbsp;
  <a href="#action">See It In Action</a> &nbsp;·&nbsp;
  <a href="#quickstart">30s Quick Start</a> &nbsp;·&nbsp;
  <a href="#executors">11 Executors</a> &nbsp;·&nbsp;
  <a href="#reference">Reference</a>
</p>

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/panel-light.png">
  <img alt="Guanjia Local Control Panel" src="docs/assets/panel-dark.png" width="94%">
</picture>

<br/>
<sub>Built-in local control panel (<code>127.0.0.1:18765</code>, Chinese UI) — live concurrency slots, on-demand 5h/weekly quota probes, rate-limit cooldowns, and account pool management across 11 CLI and web executors.</sub>

</div>

---

<a id="vs"></a>

## 🥊 3-Second Mental Model: How Is Guanjia Different from T3 Code & Magpie?

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/compare-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/compare-en-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia Architecture Comparison" src="docs/assets/compare-en-dark.svg" width="100%">
</picture>
</div>

<br/>

Suppose you have **Claude Code, Codex, Qoder, and DeepSeek** on your machine and need to refactor a core module with full unit tests. Each tool solves a completely different layer:

- **[T3 Code](https://github.com/pingdotgg/t3code) = A new multi-screen control room where YOU are the foreman**<br/>
  You switch into T3 Code's desktop/web/mobile UI and manually split tasks, open 3 agent threads, switch tabs, click approvals, and handle branches yourself.
- **[Magpie](https://github.com/yetone/magpie) = A bigger fuel tank for 1 car**<br/>
  Pools multiple AI subscriptions behind one local HTTP proxy URL so a single coding tool won't run out of quota. **It swaps fuel tanks when one runs dry, but you're still driving one car on one thread — no parallel worker fleet or code merging.**
- **Guanjia (管家) = Gives your main AI a local engineering crew so IT is the foreman**<br/>
  **Keep the IDE/CLI you already love** (Claude Code, Cursor, Codex, Qoder, etc.) and talk to one main AI. It breaks the task down via MCP and fans work out in parallel across your local native CLIs and web AIs — each write runs in an isolated sandbox, passes objective tests, and 3-way merges cleanly before reporting back.

| | T3 Code | Magpie | Guanjia (管家) |
| :--- | :--- | :--- | :--- |
| **Simple Analogy** | A new multi-screen control room | A bigger fuel tank for 1 tool | **A local engineering crew under your main AI** |
| **Who Splits & Tracks Work?** | **You** manually juggle threads | Single tool on one thread | **Your main AI** splits, dispatches & verifies |
| **Switch Your IDE/CLI?** | Yes (move into T3 Code) | No (rewire Base URL) | **No** (add 1 stdio MCP entry) |
| **What Gets Pooled?** | Human-driven agent threads | HTTP LLM API quotas | **Full native CLI toolchains + Web AI sessions** |
| **Parallel Write Safety** | Human-managed branches/merges | N/A (API forwarding only) | **Isolated worktree/copy + test gate + 3-way merge** |
| **Multi-Stage & Guardrails** | Manual thread by thread | None | **Built-in DAG + resume + anti-recursion guard** |

> [!TIP]
> **They don't compete — you can stack them:**
> - Love **T3 Code's** desktop/mobile approval UI? Plug Guanjia MCP into your main agent inside T3 Code so a single thread can fan out parallel multi-account workers underneath.
> - Already using **Magpie** to keep your flagship agent powered? Let Magpie keep your main AI fueled while Guanjia offloads parallel edits, codebase research, and independent reviews to your native CLI and web fleet.

---

<a id="why"></a>

## 💡 Real Pain Points Guanjia Eliminates

| Without Guanjia | With Guanjia |
| :--- | :--- |
| **Hit a 5-hour or weekly rate limit mid-refactor** while your other subscriptions and backup accounts sit idle | **Isolated Multi-Account Pool & Auto-Failover**: load-balances by executor utilization and idle slots, cools down rate-limited accounts, skips confirmed broken auth immediately, and hands off stalled sessions via `sessionHandoff` |
| **Want 3–4 agents coding in parallel**, but manually juggling terminals, worktrees, and merge conflicts is brutal | **Dirty-Tree Worktree Isolation & 3-Way Safe Merge**: snapshots even your uncommitted WIP into isolated workspaces in parallel; serially merges back only when tests pass with zero conflicts (otherwise `task.diff` / `conflict.diff` are preserved, never clobbered) |
| **Sub-agents love claiming *"Fixed!"*** while tests were never run or are still failing | **Objective Acceptance Gates**: enforce `expectedArtifacts` and `acceptance` checks (file assertions, reply checks, or allowlisted `python`/`node` test scripts with `shell=False`) before anything touches your repo |
| **Flagship model context gets burned on grunt work** before architecture & review even begin | **Keep Your Main AI Focused**: delegate codebase search, parallel implementation, and adversarial code reviews so your main chat sees only verified diffs and test outputs |
| **Worried multi-agent tools will break desktop logins** or recursively spawn infinite sub-agents | **Zero-Pollution Credentials & Anti-Recursion Guard**: accounts live in isolated `~/.guanjia/native-accounts` profiles; every worker inherits `GUANJIA_HOOK_ROLE=worker`, hiding all Guanjia tools and blocking recursion |

---

<a id="action"></a>

## 🎬 See It In Action

Stay in your normal **Claude Code / Cursor / Codex / Antigravity / Qoder** chat and send one plain prompt:

> *"Refactor the checkout module, add unit tests, run an independent adversarial review, and report back with the real test output and diff."*

Here is what Guanjia orchestrates behind the scenes:

```mermaid
flowchart LR
    User["👤 One Prompt in Your Normal Host"] --> Lead["🧠 Main AI (Tech Lead)<br/>Checks guanjia_status slots<br/>Submits guanjia_workflow DAG"]

    Lead --> W1["🖥️ Codex #1<br/>Worktree A: Core refactor"]
    Lead --> W2["🖥️ Qoder #1<br/>Worktree B: Unit tests"]
    Lead --> W3["🌐 DeepSeek Web<br/>Read-only edge-case audit"]

    W1 --> Gate["✅ Acceptance Gate + 3-Way Merge<br/>Allowlisted test scripts & artifacts<br/>Serial conflict-free merge"]
    W2 --> Gate
    W3 --> Review

    Gate --> Review["🔍 Adversarial Review (guanjia_review)<br/>Fresh executor hunts counterexamples<br/>VERDICT: PASS / FIX_REQUIRED"]
    Review --> Done["📦 Main AI delivers verified diff & test output"]
```

- **Hit a rate limit mid-run?** Guanjia cools down that account and routes to the next healthy slot automatically — or hands off an active conversation with `sessionHandoff`.
- **Need to cancel or recover after a disconnect?** Call `guanjia_stop` to cancel in-flight/queued runs, or `guanjia_workflow_resume` to pick up an unfinished DAG by `cwd` or `workflowId`.

---

<a id="quickstart"></a>

## ⚡ 30-Second Quick Start

### 1. Install

```bash
git clone https://github.com/bystery/guanjia.git
cd guanjia
python -m pip install .
```

### 2. Add to Any stdio MCP Host

Paste this into your MCP config (**Claude Code, Codex, Antigravity, Qoder, WorkBuddy, ZCode, Cursor**, etc.):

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
> If your host cannot find `guanjia-mcp` (common on Windows when Python's `Scripts` directory isn't on `PATH` or inside a virtualenv), specify the full path to `guanjia-mcp.exe` or use the direct source-checkout config in [Technical Reference](#reference).

### 3. Connect Your Accounts & Go

Once your MCP host connects to `guanjia-mcp`, the local control panel starts automatically at **`http://127.0.0.1:18765/`**:

- Ask your AI in chat: **`"Open guanjia_panel"`** (launches directly in your browser);
- Or run `guanjia-panel` standalone in a terminal *(foreground process; closing the terminal stops that panel instance)*.

Sign in to your CLI accounts (or click to launch the dedicated debug browser for web AIs), rank your preferred models and concurrency limits, and start delegating right from your usual chat.

---

<a id="executors"></a>

## 🧩 11 Built-in Executors (Global + China Ecosystem)

> **Two distinct roles — zero confusion:**
> - **Commander (MCP Host)**: Any stdio MCP client can lead the team — **Claude Code, Cursor, Codex, Antigravity, Qoder, WorkBuddy, ZCode**, etc.
> - **Executors (Local Worker Crew)**: The **9 local CLI agents + 2 web AIs** below are Guanjia's built-in workers, preserving each CLI's native code tools and subscription perks.

| Kind | Executor | Backend ID | Highlights |
| :--- | :--- | :--- | :--- |
| 🖥️ **CLI** | **Codex** | `codex` | Isolated multi-account pool · 5h/weekly quota probes · native `app-server` sessions |
| 🖥️ **CLI** | **Antigravity** | `antigravity` | Isolated multi-account pool · quota & model discovery · ACP managed sessions |
| 🖥️ **CLI** | **Qoder / Qoder CN / QoderWork CN** | `qoder`, `qoder_cn`, `qoderwork_cn` | Isolated multi-account pool · native SDK bridge · effort & context window controls |
| 🖥️ **CLI** | **WorkBuddy CN / WorkBuddy AI** | `workbuddy`, `workbuddy_ai` | Isolated multi-account pool · structured auth & failover · effort & context controls |
| 🖥️ **CLI** | **ZCode** | `zcode` | Isolated multi-account pool · app-server bridge · BigModel & Z.ai dual login |
| 🖥️ **CLI** | **CatPaw (妙手)** | `miaoshou` | Isolated multi-account pool · native catalog & quota sync |
| 🌐 **Web** | **DeepSeek Web** | `deepseek_web` | One-click dedicated CDP browser · read-only analysis & review · anti-resend journal |
| 🌐 **Web** | **Gemini Web** | `gemini_web` | One-click dedicated CDP browser · read-only analysis & review · anti-resend journal |

---

<a id="capabilities"></a>

## ✨ Key Capabilities

### 🔄 Isolated Multi-Account Pools & Resilient Failover
- **Zero Desktop App Interference**: Connect multiple accounts per executor under `~/.guanjia/native-accounts` without disturbing your desktop logins.
- **Load-Balanced Routing & Handoff**: Global and per-account concurrency caps, utilization/idle-based rotation, automatic `NOT_SENT` failover, rate-limit cooldown, instant skip on confirmed auth errors, and `sessionHandoff` when an active session hits a wall.

### 🛡️ Parallel Write Isolation & 3-Way Safe Merge
- **Git Repositories**: Snapshots your live workspace (including uncommitted local edits) into a baseline commit and runs writes in a detached **Git worktree** (respecting `.gitignore` and excluding `.butler-workflow*`).
- **Non-Git Directories**: Runs in a **filtered working copy** (automatically skipping `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `id_rsa*`, `node_modules`, `.venv`, build output dirs, symlinks, and Windows junctions) backed by a temporary bare Git object store for true 3-way conflict detection.
- **Objective Acceptance Gates**: Define `expectedArtifacts` and `acceptance` rules (`file_contains`, `file_not_empty`, `reply_non_empty`, `reply_contains`, or allowlisted `script` runs with `shell=False`). Changes merge back serially only after passing with zero conflicts — otherwise `task.diff` and `conflict.diff` are preserved.

### 🔀 Declarative DAG Workflows & 3 Built-in Role Prompts
- **Built-in DAG Engine (`guanjia_workflow`)**: Express parallel and dependent tasks (`tasks` or `stages`, `deps`, `maxParallel` 1–16) with checkpoint resume (`guanjia_workflow_resume`) and clean cancellation (`guanjia_stop`).
- **3 Built-in MCP Prompts**:
  - `guanjia_delegate`: break down, dispatch, and verify a goal end-to-end;
  - `guanjia_investigate`: read-only root-cause investigation with `file:line` call chains;
  - `guanjia_review`: independent adversarial review outputting `VERDICT: PASS` or `VERDICT: FIX_REQUIRED` with `file:line` and minimal repros.

### 🎛️ Visual Model Priority & Execution Permissions
Reorder model priority per executor with `↑` / `↓`, tune reasoning effort and context window *(where supported by the executor)*, and switch between **`full`** *(default autonomous)* and **`accept-edits`** *(enforced per each CLI's native permission policy)* right from the panel:

<div align="center">
  <img alt="Guanjia Model Priority and Permissions Dialog (illustration)" src="docs/assets/panel-models.png" width="74%">
</div>

---

<a id="requirements"></a>

## 📋 Requirements & Security Boundaries

| Dependency | Minimum Version | Purpose |
| :--- | :--- | :--- |
| **OS** | **Windows** | Windows-first; CI-tested on `windows-latest` |
| **Python** | **3.12+** | Runs the MCP server, SQLite queue scheduler, and local panel |
| **Node.js** | **22+** | Runs CLI bridges and the web CDP driver (uses native global `WebSocket`) |
| **Git** | **2.38+** | Worktree isolation snapshots and 3-way safe merge (`git merge-tree --write-tree`) |
| **Chrome / Edge** | *(Optional)* | Only needed for `deepseek_web` / `gemini_web` executors |

> [!NOTE]
> **100% Local, Zero Relay Servers**: Guanjia runs strictly under your Windows user account, binds its panel exclusively to `127.0.0.1` with a per-instance action key, and never resells tokens or uploads your code to any third-party server. See [SECURITY.md](SECURITY.md) for isolation boundaries and permission modes.

---

<a id="reference"></a>

## 📚 Technical Reference

<details>
<summary><b>🏗️ Architecture Overview</b></summary>

```mermaid
flowchart LR
    Host["Any stdio MCP Host<br/>Claude Code · Cursor · Codex · Qoder · Antigravity"]
    MCP["Guanjia MCP<br/>8 Public Tools · Guides · Anti-Recursion"]
    Panel["Control Panel<br/>127.0.0.1:18765"]
    Queue["SQLite Queue &<br/>Isolated Account Pool"]
    Safe["Isolated Workcopy<br/>+ Auto Acceptance & 3-Way Merge"]
    Fleet["9 Local CLI + 2 Web Executors<br/>Codex · Antigravity · Qoder · WorkBuddy · ZCode · CatPaw · DeepSeek · Gemini"]

    Host <-->|"stdio MCP"| MCP
    Panel <-->|"loopback HTTP"| Queue
    MCP --> Queue
    Queue --> Safe
    Safe --> Fleet
```

</details>

<details>
<summary><b>🔧 8 Public MCP Tools, Resources & Prompts</b></summary>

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
<summary><b>⚙️ Run from Source, Panel Daemon, Autostart & Environment Variables</b></summary>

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
<summary><b>🧪 Development & Testing</b></summary>

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

</details>

---

<div align="center">

**[MIT License](LICENSE)** · Built for developers who want their AI subscriptions working together instead of hitting rate limits alone.

</div>
