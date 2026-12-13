# Security

Guanjia runs under your Windows account. Its executors can access files and
services available to that account, subject to the selected executor's permission
mode. Run it in workspaces and with accounts you authorize for delegation.

## Local accounts and isolation

Some adapters use the official client's local installation or isolated profile
data under `native-accounts` to start a session. These integrations depend on
the installed client version.

Guanjia keeps connected CLI accounts under its `native-accounts` data directory
(default `~/.guanjia`). Keep `GUANJIA_DATA_DIR` under your private Windows user
profile rather than a shared or public folder, as credential files rely on
Windows user-directory permissions. By default Guanjia does not restrict
workspace paths; configure `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` or
`GUANJIA_ALLOWED_ROOTS` if you want to limit which directories executors may
target. The web executors use a dedicated Chrome or Edge profile. For parallel
workflow tasks, Git worktrees or filtered copies isolate working files. The copy
filter skips common secret files and the executors still run with your Windows
account's filesystem and network permissions.

## Panel and execution permissions

The panel listens on `127.0.0.1`. Its server injects a per-instance action key
into the page. Embedded MCP panels receive the key through the local tool response.
Keep the listener on loopback and keep tool responses containing keys private.

The default execution permission is `full`. To use the more restrictive mode,
open the panel, select the CLI executor and save **允许编辑** (`accept-edits`)
under its permission settings. The executor determines the precise prompts and
restrictions for that mode.

Report suspected vulnerabilities privately via GitHub Security Advisories
(`https://github.com/bystery/guanjia/security/advisories/new`). Include the
Guanjia and executor versions and keep credentials and complete logs out of the
report.
