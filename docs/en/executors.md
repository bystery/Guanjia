# Built-in Executors

[← Back to README](../../README_en.md) · [简体中文](../executors.md)

Guanjia separates orchestration into two roles:

- **Commander (MCP Host)**: Any stdio MCP client — **Claude Code, Cursor, Codex, Antigravity, Qoder, WorkBuddy, ZCode**, etc.
- **Executors (Local Worker Backends)**: **6 local official CLI families (9 regional/edition backends) + 2 read-only web executors**.

## Backend Overview

- Every **CLI executor** supports isolated multi-account pools stored under `~/.guanjia/native-accounts`, leaving your desktop app login state untouched.
- Every **web executor** launches a dedicated CDP debug browser (Chrome / Edge) for read-only analysis, design reviews, and edge-case discovery without modifying repository files.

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

## Model Priority & Execution Permissions

In the local control panel (`http://127.0.0.1:18765/`), open model settings for any executor to:

- Reorder model fallback priority with `↑` / `↓`;
- Configure reasoning effort and context window;
- Switch execution permissions between **`full`** and **`accept-edits`** per executor.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/panel-models.png">
  <source media="(prefers-color-scheme: light)" srcset="../assets/panel-models-light.png">
  <img alt="Guanjia Model Priority and Permissions Dialog" src="../assets/panel-models.png" width="76%">
</picture>
</div>
