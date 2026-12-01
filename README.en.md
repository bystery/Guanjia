# Guanjia

[简体中文](README.md) · [Security](SECURITY.md)

Guanjia runs on Windows 10 and 11 and works with any standard stdio MCP host
(including Qoder, ZCode, Codex, Cursor, Claude Desktop, and Antigravity). The web
panel and runtime messages are currently in Chinese.
The MCP server delegates tasks to locally installed AI clients.
It queues CLI work, routes jobs to configured accounts and models (or a
caller-specified executor), and tracks results by run ID. DeepSeek and Gemini
web sessions support text consultations through a dedicated Chrome or Edge profile.

```mermaid
flowchart LR
    Host[MCP host] --> Server[Guanjia MCP]
    Server --> Queue[CLI dispatch queue]
    Server --> Web[Browser consultations]
    Queue --> Clients[Local CLI clients]
    Queue --> DB[(SQLite)]
    Clients --> Runs[Run receipts and logs]
    Web --> Runs
    Runs --> Server
```

## Get started

1. Install Python 3.12+ and Node.js 18+ on Windows 10 or 11.
2. Clone this repository, then run `python -X utf8 bin/launch_mcp.py --probe`
   and `python -X utf8 bin/launch_mcp.py --panel`.
3. Open the panel at `http://127.0.0.1:18765/`. Add an account for an executor,
   enable that executor, and save its model order.
4. Configure your MCP host to launch the server over stdio. Substitute the absolute
   path to your checkout in this example.

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/plugins/guanjia/bin/launch_mcp.py"]
    }
  }
}
```

For an installed package, use `python -m pip install .`, then `guanjia-mcp`
and `guanjia-panel`. Set `GUANJIA_PICKER_PORT` to change the loopback port or
pass `--no-panel` to skip automatic panel startup.

Qoder plugin and standalone MCP installations default to `~/.guanjia`. When
that directory is missing or empty and `~/.qoder-cn/guanjia` contains data,
Guanjia uses the legacy directory. Set `GUANJIA_DATA_DIR` to select a directory
explicitly.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `guanjia_status` | Inspect available executors, queue slots and backlog. |
| `guanjia_dispatch` | Submit one task and return its run ID. |
| `guanjia_result` | Read a run's status, reply and verified artifacts. |
| `guanjia_wait` | Wait up to 25 seconds for the same run. |
| `guanjia_stop` | Request cancellation and check for executor confirmation. |
| `guanjia_workflow` | Submit tasks with dependencies. |
| `guanjia_workflow_resume` | Resume unfinished tasks from an existing workflow. |

Parallel workflow tasks in the same project use Git worktrees where possible,
with a filtered copy for other projects. Review the [security notes](SECURITY.md)
before delegating work.
