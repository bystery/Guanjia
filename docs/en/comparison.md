# Architecture Positioning: vs T3 Code, Magpie & Native Subagents

[← Back to README](../../README_en.md) · [简体中文](../comparison.md)

[T3 Code](https://github.com/pingdotgg/t3code) is a multi-thread agent client, [Magpie](https://github.com/yetone/magpie) is a local HTTP API proxy, and native subagents stay tied to a single vendor's quota and model family. **Guanjia (管家)** sits at the MCP orchestration layer — leaving your IDE/CLI untouched while letting your main AI dispatch across local official CLIs and multi-account pools.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/compare-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="../assets/compare-en-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia Architecture Comparison" src="../assets/compare-en-dark.svg" width="100%">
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
