# Architecture & Safety Mechanics

[← Back to README](../../README_en.md) · [简体中文](../architecture.md)

## System Architecture

Guanjia runs 100% locally with zero remote relay servers, orchestrating your local official CLIs and isolated credential profiles directly:

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/arch-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="../assets/arch-en-light.svg">
  <img alt="Guanjia System Architecture Overview" src="../assets/arch-en-dark.svg" width="100%">
</picture>
</div>

---

## Isolated Multi-Account Pools & Load Balancing

- **Isolated Account Profiles**: Connect multiple accounts per executor under `~/.guanjia/native-accounts` without altering your desktop app login state.
- **Resilient Scheduling**:
  - Global and per-account concurrency caps with utilization and idle-based routing;
  - Automatic `NOT_SENT` failover, brief rate-limit cooldowns that seamlessly shift load to the next healthy account, and instant skip on confirmed auth failures;
  - `sessionHandoff` transfers an active goal to a fresh session if a conversation stalls or hits quota limits.

---

## Parallel Write Isolation, Acceptance Gates & 3-Way Safe Merge

- **Git Repositories**: Snapshots your live workspace (including uncommitted edits) into a baseline commit and runs writes in detached **Git worktrees** in parallel (respecting `.gitignore` and excluding `.butler-workflow*`).
- **Non-Git Directories**: Runs in a **filtered working copy** that automatically skips secrets, dependencies, build directories, and links (`.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `id_rsa*`, `node_modules`, `.venv`, common build outputs, symlinks, and Windows junctions), backed by a temporary bare Git object store for 3-way conflict detection.
- **Objective Acceptance Gates**: Define `expectedArtifacts` and `acceptance` checks (`file_contains`, `file_not_empty`, `reply_non_empty`, `reply_contains`, and allowlisted `python`/`node` test scripts executed with `shell=False`).
- **3-Way Safe Merge**: Changes merge serially via `git merge-tree --write-tree` only after all gates pass with zero conflicts; conflicts preserve `task.diff` / `conflict.diff` and never overwrite local files.

---

## Declarative DAG Engine, Anti-Recursion Guard & Local Boundary

- **DAG Workflows (`guanjia_workflow`)**: Express parallel and dependent tasks (`tasks` or `stages`, `deps`, `maxParallel` 1–16) with checkpoint resume (`guanjia_workflow_resume` by `cwd` or `workflowId`) and cancellation (`guanjia_stop`).
- **Protocol-Level Anti-Recursion**: Every worker subprocess inherits `GUANJIA_HOOK_ROLE=worker`, hiding all Guanjia MCP tools at handshake time to prevent recursive loops.
- **Local-Only Boundary**: The control panel binds strictly to `127.0.0.1` with a per-instance action key and exposes no LAN or public endpoints.
