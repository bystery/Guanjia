# Configuration, Operations & Troubleshooting

[← Back to README](../../README_en.md) · [简体中文](../configuration.md)

## Requirements

| Dependency | Minimum Version | Purpose |
| :--- | :--- | :--- |
| **OS** | **Windows** | CI-verified on `windows-latest` |
| **Python** | **3.12+** | Runs the MCP server, SQLite queue scheduler, and local panel |
| **Node.js** | **22+** | Runs CLI bridges and the web CDP driver (uses native global `WebSocket`) |
| **Git** | **2.38+** | Worktree isolation snapshots and 3-way safe merge (`git merge-tree --write-tree`) |
| **Chrome / Edge** | *(Optional)* | Needed for `deepseek_web` / `gemini_web` executors |

---

## Run Directly from Source (without `pip install`)

If you prefer not to install into your Python environment, point your MCP client straight at `bin/launch_mcp.py`:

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

---

## CLI Utilities (run from the cloned repo root)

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

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GUANJIA_DATA_DIR` | `~/.guanjia` | SQLite state, isolated account profiles, and logs |
| `GUANJIA_RUNS_ROOT` | `<GUANJIA_DATA_DIR>/runs` | Run outputs and workflow state |
| `GUANJIA_PICKER_PORT` | `18765` | Loopback panel port (pass `guanjia-mcp --no-panel` to disable) |
| `GUANJIA_ALLOWED_ROOTS` | *(empty)* | Allowed workspace roots (overridden by `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` if present) |
| `GUANJIA_NODE` | `node` on `PATH` | Explicit path to the `node` executable |

---

## Troubleshooting

- **No dispatchable executors**: Open `guanjia_panel` (`http://127.0.0.1:18765/`) to verify CLI paths, account login status, Node.js 22+, or debug browser connection.
- **Workspace `cwd` rejected**: Add your project root to `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` (or `GUANJIA_ALLOWED_ROOTS`) and retry.
- **Acceptance failed**: Call `guanjia_result` to inspect `error`, `acceptance.errors`, and `runnerLog`.

---

## Development & Testing

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```
