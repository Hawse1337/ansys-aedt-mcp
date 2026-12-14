# AEDT guard is mandatory

- Every AEDT action goes through the `ansys-aedt` MCP tools (`mcp__ansys-aedt__*`).
- **Session start:** before the first AEDT action, call `mcp__ansys-aedt__guard_status`. If that tool
  is missing or errors, **STOP**. Do not run `ansysedt.exe`, do not import `ansys.aedt.core` /
  PyAEDT, and do not edit `.aedt` files. Ask the user to enable the guard MCP server.
- Keep `scan.enforcement == "managed_only"` and report `scan.unmanaged`. For a user-selected
  idle window in that list, call `adopt_aedt_session` with its PID and exact `create_time`
  as `expected_create_time`. Wait for the operator to confirm on Windows. Stop on refusal.
- Respect `access=read_only`. Use `read_existing_report(pid=...)` for current plots. Revoke
  access with `release_adopted_session` using the original PID and timestamp. Never close
  the user's window or projects.
- Never set `AEDT_MCP_ALLOW_UNMANAGED`, `AEDT_ALLOW_UNGUARDED`, `AEDT_MCP_ALLOW_ARBITRARY_CODE`,
  `AEDT_GUARD_ALLOW_CREATE`, `AEDT_GUARD_ATTACH_OPEN` or `AEDT_GUARD_SEARCH_DIRS` yourself; those are
  human operator decisions in the client configuration.
- Do not change antenna geometry or project structure without explicit user approval; state the
  change, the expected effect and the evidence you will collect.
- Do not drive the AEDT GUI through computer-use/browser automation; use the guard tools.
