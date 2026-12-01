# Security

Guanjia runs under your Windows account. Its executors can access files and
services available to that account, subject to the selected executor's permission
mode. Run it in workspaces and with accounts you authorize for delegation.

## Local accounts and isolation

Some adapters use the official client's local installation or isolated profile
data under `native-accounts` to start a session. These integrations depend on
the installed client version.

Guanjia keeps connected CLI accounts under its `native-accounts` data directory.
The web executors use a dedicated Chrome or Edge profile. For parallel workflow
tasks, Git worktrees or filtered copies isolate working files. The copy filter
skips common secret files and the executors still run with your Windows account's
filesystem and network permissions.

## Panel and execution permissions

The panel listens on `127.0.0.1`. Its server injects a per-instance action key
into the page. Embedded MCP panels receive the key through the local tool response.
Keep the listener on loopback and keep tool responses containing keys private.

The default execution permission is `full`. To use the more restrictive mode,
open the panel, select the CLI executor and save **允许编辑** (`accept-edits`)
under its permission settings. The executor determines the precise prompts and
restrictions for that mode.

Report suspected vulnerabilities privately through the maintainer's GitHub
contact channels. Include the Guanjia and executor versions and keep credentials
and complete logs out of the report.
