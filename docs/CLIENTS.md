# Agent client integration (DSH and Codex)

The guard is only effective when the agent's MCP client actually speaks to it. This page gives
working configurations and the fail-closed instruction both clients should carry.

Core rule for every client:

> If the guard MCP tools are not visible in the session, stop. Do not launch `ansysedt.exe`, do not
> import PyAEDT, do not edit `.aedt` files. Ask the user to connect the guard.

## Existing windows

With either client, keep `managed_only` enabled and use the regular guard connection.
In `guard_status`, find the exact PID the user selected. If registered, connect by PID.
For a row in `scan.unmanaged`, pass its PID and full creation timestamp to
`adopt_aedt_session(pid=..., expected_create_time=...)`. Only the local Windows operator
may confirm. If needed, supply a verified `grpc_port` for this PID. Never try successive
ports, another desktop or a new launch after a refusal.

Check the returned `access`. For `read_only`, query the active project or call
`read_existing_report(pid=...)` to list reports. Supply an exact `report_name`, a new
absolute `output_dir` and `format="csv"` or `format="jpg"` to export one. For `guarded`,
normal builder and solve checks still apply. Keep the user's projects open.

`release_connection` detaches the broker. To revoke access across workers sharing the same
state directory in this Windows user session, call
`release_adopted_session(pid=..., expected_create_time=...)` with the original values.
Revocation leaves AEDT open and does not interrupt an ongoing solve.

If using Aster with the same guard, use `aster session list`, `aster session adopt --pid <PID>`
and `aster session release --pid <PID>`. Add `--expected-create-time <create_time>` to pin
the process from an earlier listing. Replace the placeholders with values from that row.

## DeepSeek Harness (DSH)

Install the guard as an MCP bundle (configuration-only). A ready bundle lives in
`examples/clients/dsh/aedt-guard-mcp/`; install its directory through **Plugins → Add plugin** or
the `plugin_manager` tool's `install_bundle` action.

After installation and a new session, these tools appear:

```text
mcp__aedt__check_aedt_installed
mcp__aedt__list_aedt_sessions
mcp__aedt__guard_status
mcp__aedt__adopt_aedt_session
mcp__aedt__read_existing_report
mcp__aedt__release_adopted_session
mcp__aedt__launch_aedt
mcp__aedt__connect_to_aedt
mcp__aedt__run_python_code   (refused by default; operator opt-in only)
mcp__aedt__run_approved_builder  (allowlisted builder + typed params; autonomous path)
...
```

`run_python_code` / `run_python_script` are **disabled by default**. For repeated modelling, use
`run_approved_builder` with an operator allowlist (script hash + typed params + output roots); it
is the autonomous path and needs no per-run code opt-in. See docs/BUILDERS.md.

`run_python_code` / `run_python_script` are **disabled by default**. Enable them only for a
supervised session (`AEDT_MCP_ALLOW_ARBITRARY_CODE=1`); an autonomous loop should use the
dedicated tools instead.

Verification:

1. `mcp__aedt__check_aedt_installed` → AEDT/PyAEDT present.
2. Check `scan.enforcement == "managed_only"` in `mcp__aedt__guard_status` and report
   any entries in `scan.unmanaged`. See [Existing windows](#existing-windows) to use one.
3. For a new desktop, `mcp__aedt__launch_aedt` returns `managed: true`. Check its entry in
   `managed_sessions` and `scan.managed`.

Add the fail-closed rule to the agent instructions/skill (for example in an `AGENTS.md` or an AEDT
skill body):

```text
AEDT GUARD IS MANDATORY
- If mcp__aedt__* tools are missing, STOP. Do not run ansysedt.exe, PyAEDT, or edit .aedt files.
- Attach only through the guard. Use adopt_aedt_session for a user-selected idle window
  and wait for the operator's Windows confirmation. Stop on refusal.
- Never set AEDT_MCP_ALLOW_UNMANAGED, AEDT_ALLOW_UNGUARDED, AEDT_MCP_ALLOW_ARBITRARY_CODE,
  AEDT_GUARD_ALLOW_CREATE, AEDT_GUARD_ATTACH_OPEN or AEDT_GUARD_SEARCH_DIRS. These are human
  operator decisions in the client configuration; an autonomous run must stop instead.
- Report mcp__aedt__guard_status before claiming a session is trustworthy.
```

## OpenAI Codex

`config.toml` (global `~/.codex/config.toml` or project `.codex/config.toml`):

```toml
[mcp_servers."ansys-aedt"]
command = 'C:\ProgramData\ansys-aedt-mcp\.venv\Scripts\python.exe'
args = ['C:\ProgramData\ansys-aedt-mcp\mcp_server.py']
cwd = 'C:\ProgramData\ansys-aedt-mcp'
startup_timeout_sec = 300
tool_timeout_sec = 2400
required = true
default_tools_approval_mode = "prompt"
disabled_tools = ["run_python_code", "run_python_script"]

[mcp_servers."ansys-aedt".env]
AEDT_VERSION = '2026.1'
AEDT_INSTALL_DIR = 'D:\ANSYS Inc\v261\AnsysEM'
AEDT_WORKER_TIMEOUT = '1800'
AEDT_LAUNCH_TIMEOUT = '240'
```

Put the same fail-closed rule in the project's `AGENTS.md` so the Codex agent sees it:

```markdown
## AEDT guard is mandatory
- Use the `ansys-aedt` MCP tools for every AEDT action.
- If those tools are unavailable, STOP — never use shell-level PyAEDT or `ansysedt.exe`.
- Never set AEDT_MCP_ALLOW_UNMANAGED, AEDT_ALLOW_UNGUARDED, AEDT_MCP_ALLOW_ARBITRARY_CODE,
  AEDT_GUARD_ALLOW_CREATE, AEDT_GUARD_ATTACH_OPEN or AEDT_GUARD_SEARCH_DIRS yourself; the human
  operator sets those in the client configuration and restarts the MCP connection.
- Call `guard_status` before a measured run and report unmanaged sessions.
- For a user-selected idle window, request `adopt_aedt_session` and wait for the operator
  to approve on Windows. Stop on refusal. Never close the user's desktop.
```

Approval posture: Codex `approval_policy`/`sandbox_mode` govern shell execution, not MCP tool calls.
For the guard MCP row set `required = true` (fail the session when the guard cannot start) and
`default_tools_approval_mode = "prompt"` (ask before guard tool calls), and disable the arbitrary
code tools unless needed: `disabled_tools = ["run_python_code", "run_python_script"]`. The guard's
managed-session refusal is independent of those settings and still stops attach to unmanaged
sessions. Verify with `codex mcp get ansys-aedt`.

Example files: `examples/clients/codex/config.toml`, `examples/clients/codex/AGENTS.md`.

## Optional AEDT debug entry

Keep the guarded server for Aster and registered Builders. For interactive model development,
add a second stdio server named `ansys-aedt-debug` with the same Python, script and installation
paths. Add `--debug` after the script path, and set the installed `AEDT_VERSION`. For example:

```toml
[mcp_servers."ansys-aedt-debug"]
command = 'C:\ProgramData\ansys-aedt-mcp\.venv\Scripts\python.exe'
args = ['-B', 'C:\ProgramData\ansys-aedt-mcp\mcp_server.py', '--debug']
cwd = 'C:\ProgramData\ansys-aedt-mcp'
required = false
startup_timeout_sec = 60
tool_timeout_sec = 2400
default_tools_approval_mode = "prompt"

[mcp_servers."ansys-aedt-debug".env]
AEDT_VERSION = '2023.1'
AEDT_INSTALL_DIR = 'C:\Program Files\AnsysEM\v231\Win64'
```

1. Sign in with the Windows account that runs the MCP client. In **AEDT Builder Approver**, enable
   **调试模式** and confirm the warning. It starts off for accounts that have not enabled it.
2. Select `ansys-aedt-debug` and call `guard_status` to find that account's debug workspace.
   Copy the project to the workspace, or create a new project there, then use `launch_aedt` from
   the debug entry. Use its returned PID or port for subsequent modelling and solving.
3. Turn off **调试模式** to block new debug operations. Calls already accepted can finish. The
   normal MCP and running Aster optimizations keep their own sessions, settings and records.

Debug mode offers the standard modelling and simulation tools without approval or run tokens.
It restricts targets to AEDT sessions launched by that debug connection and file paths to the
account's debug workspace (on Windows, `%LOCALAPPDATA%\ansys-aedt-mcp\debug-workspace`). It does
not expose arbitrary Python, Builder approval writes, or campaign administration. Use separate
Windows accounts with appropriate filesystem access for different users on a shared server.

## What the client-side rule cannot do

Client instructions are advisory. The guard's managed-session refusal and worker-level arbitrary-code
gate are server-side controls, but the registry and audit files are same-user-writable. For a hard
boundary, isolate the solver at OS level (separate account/VM); see `docs/THREAT_MODEL.md`.
