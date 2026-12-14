# Threat model

`ansys-aedt-mcp` is a **lifecycle and evidence guard** for AEDT automation. It is not an OS
sandbox. This document states exactly what it can and cannot enforce, so nobody mistakes it for a
security boundary it is not.

## Assets

1. AEDT project files (`.aedt`) and their solved results.
2. The user's interactive AEDT sessions and unsaved work.
3. Solve evidence (S11, far fields, native reports) attributed to a design.
4. The user's approval to change design geometry or run solves.

## Adversaries

- **In scope:** an AI agent or script that uses the guard's MCP tools (or the guard worker API) and
  tries to attach to AEDT sessions, modify projects or run solves without going through the guarded
  path.
- **Out of scope:** a process with the same Windows user and unrestricted shell access. Such a
  process can start `ansysedt.exe`, import PyAEDT and drive AEDT directly. No Python-level guard can
  prevent that; only OS isolation can.

## Controls (v1.6.0)

| control | behaviour |
|---|---|
| managed-session registry | every AEDT launched through the guard is recorded (PID, process create time, gRPC port, launch source, verified flag) in a state file; the file is user-writable, so treat it as an integrity/visibility control, not a security boundary |
| managed-only attach | `connect_to_aedt` / PyAEDT attach through the guard refuses PIDs/ports that are not in the registry; escape hatch `AEDT_MCP_ALLOW_UNMANAGED=1` is an explicit human opt-in |
| existing Windows desktop | `adopt_aedt_session` requests local operator confirmation for one visible window in the same Windows account and login session. It verifies PID, exact creation time, executable, live AEDT version and any gRPC listener ownership before registration. |
| unmanaged detection | `guard_status` classifies every live `ansysedt.exe` as managed or unmanaged and reports the enforcement mode |
| command audit | MCP worker calls append a JSONL line (command, target, allow/refuse, argument hash) to `<state>/guard_audit.jsonl`; this is best-effort, excludes launch readiness, and is user-writable |
| arbitrary code off by default | `run_python_code` / `run_python_script` are refused unless `AEDT_MCP_ALLOW_ARBITRARY_CODE=1` is set by the operator; they can otherwise forge managed records or attach directly |
| analysis enforcement (pre-existing) | when `AEDT_GUARD_ENFORCE=1`, analysis submissions need a valid run token; `AEDT_ALLOW_UNGUARDED=1` records an escape-hatch bypass |

State location: `%LOCALAPPDATA%\ansys-aedt-mcp` (override with `AEDT_MCP_STATE_DIR`).

## Operator-owned windows

An `operator.adopted` registration is shared by workers using the same state directory
in the same Windows user session. Each new command checks the grant. A known running solve
prevents adoption. A COM-only connection or uncertain solver status restricts access to
read-only operations, including export of existing reports to a new directory. A verified
idle gRPC connection can use guarded tools. The normal builder and analysis policies apply.

The guard disables the close watcher and rejects requests to close user projects, abort
analysis or execute arbitrary scripts on the adopted window. Disconnecting leaves the grant
in place until `release_adopted_session` or process exit. Revocation prevents further use
of that grant. It cannot cancel an operation already underway. Only adopt an idle window
you intend to share, and release it before resuming interactive work.

## Residual risks (known, accepted or mitigated outside the guard)

1. **Same-user direct AEDT.** A shell with the user's rights can launch AEDT directly and bypass all
   MCP controls. Mitigation: run the agent under a restricted account (AppLocker/WDAC deny
   `ansysedt.exe`; separate Windows account/service for AEDT+guard), or run AEDT in a separate
   VM/container and expose only the guard service.
2. **Arbitrary code tools.** `run_python_code` / `run_python_script` are refused by default at both
   the MCP surface and the real worker backend; a human operator can enable them for a supervised
   session. When enabled, code runs inside the worker and can do anything the worker can do,
   including bypassing the guard's own checks; the textual analysis scan is not a sandbox. Prefer
   dedicated tools and `AEDT_GUARD_ENFORCE=1` for production campaigns.
2b. **Approved builders.** `run_approved_builder` executes an operator-allowlisted script with
   typed parameters. The allowlist and script are same-user-writable unless OS ACLs are applied;
   approved code can still call arbitrary PyAEDT APIs, including analysis. The guard checks the
   exact script bytes/hash and keeps the attach-only wrapper active, but the allowlist is an
   integrity control for autonomy, not a sandbox. Keep it outside agent-writable roots, protect
   it with ACLs, or use account/VM isolation for a hard boundary. See docs/BUILDERS.md.

3. **Port reuse / PID reuse.** The registry stores process create times and prunes dead entries;
   a session that exits and a new process reusing its PID is not considered managed.
4. **Guard state / audit tampering.** A same-privilege process can edit the registry or audit file;
   both are advisory evidence. Exported tool outputs are refused paths inside the guard state dir,
   but a shell can still rewrite it. Pair the guard with file audit (4663) and process-create audit
   (4688) when accountability matters.

## Client obligations (agent side)

- **Fail closed:** if the guard MCP tools are not available in the session, do not fall back to
  direct PyAEDT or `ansysedt.exe`; stop and ask the user to enable the guard.
- Treat every guard escape variable (`AEDT_MCP_ALLOW_UNMANAGED`, `AEDT_ALLOW_UNGUARDED`,
  `AEDT_MCP_ALLOW_ARBITRARY_CODE`, `AEDT_GUARD_ALLOW_CREATE`, `AEDT_GUARD_ATTACH_OPEN`,
  `AEDT_GUARD_SEARCH_DIRS`) as a human decision, never set one inside an automated loop.
- Report `guard_status` (managed/unmanaged sessions) before claiming a session is trustworthy.

See `docs/CLIENTS.md` for concrete DSH and Codex configuration.
