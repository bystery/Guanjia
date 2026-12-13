# MCP Tools, Resources & Prompts Reference

[← Back to README](../../README_en.md) · [简体中文](../mcp-reference.md)

## 8 Public MCP Tools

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

## Built-in Protocol Helpers

- **`initialize.instructions`**: Automatically teaches your host agent core dispatch and evidence-based verification rules on connect.
- **Standard `resources`**:
  - `guanjia://guide/strategy`: Dispatch strategy and isolated merge principles;
  - `guanjia://guide/tools`: Live-synced list of ready backends and tool usage;
  - `ui://guanjia/model-picker.html`: Embedded MCP App UI.

## 3 Built-in Prompts

| Prompt | Use Case | Expected Output |
| :--- | :--- | :--- |
| `guanjia_delegate` | Parallel refactors & delivery | Decomposes goals, dispatches workers, runs acceptance checks, and merges verified diffs |
| `guanjia_investigate` | Codebase root-cause analysis | Read-only investigation returning `file:line` call chains and concrete evidence |
| `guanjia_review` | Independent adversarial review | Outputs `VERDICT: PASS` or `VERDICT: FIX_REQUIRED` with `file:line` evidence and minimal repro |
