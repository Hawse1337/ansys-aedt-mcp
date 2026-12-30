# Ansys AEDT MCP

<p>
  <a href="https://github.com/Hawse1337/ansys-aedt-mcp/actions/workflows/ci.yml"><img alt="tests" src="https://github.com/Hawse1337/ansys-aedt-mcp/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/Hawse1337/ansys-aedt-mcp/releases/latest"><img alt="release" src="https://img.shields.io/github/v/release/Hawse1337/ansys-aedt-mcp?color=e4572e"></a>
  <a href="LICENSE"><img alt="license: MIT" src="https://img.shields.io/badge/license-MIT-2a9d8f"></a>
  <img alt="python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-23262b">
  <img alt="AES 2026 R1" src="https://img.shields.io/badge/AEDT-2026%20R1-2a9d8f">
</p>

This module lets MCP clients such as Codex and DeepSeek Harness control Ansys Electronics Desktop through PyAEDT. AEDT 2026 R1 is the default and live-tested target.

**[AEDT Builder Approver 1.8.9 for Windows](https://github.com/Hawse1337/ansys-aedt-mcp/releases/download/v1.8.9/AEDT.Builder.Approver.exe)** · [Parallel simulation](#parallel-simulation) · [Preview and shortcuts](docs/BUILDERS.md#windows-gui-recommended) · [Release and checksums](https://github.com/Hawse1337/ansys-aedt-mcp/releases/tag/v1.8.9)

In **优化运行**, search by the current Aster campaign state, including **等待审批** (waiting for approval) and **预检受阻** (project preflight blocked). Press **F5** after resuming a campaign. The earlier event retains its recorded status.

**Guard rails:** managed-only AEDT attach, unmanaged-session detection, best-effort command audit, arbitrary-code off by default, and a fail-closed policy shipped for both clients. Start with [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) and [docs/CLIENTS.md](docs/CLIENTS.md); DSH/Codex ready-to-use configs and the patched AEDT skill live under [examples/clients/](examples/clients/).

## What it is

`ansys-aedt-mcp` is a guarded MCP server for Ansys Electronics Desktop. It sits between an MCP
client (DeepSeek Harness, Codex, or your own agent) and AEDT, and adds a lifecycle/evidence layer on
top of the official [PyAEDT-MCP](https://github.com/ansys/pyaedt-mcp):

- managed AEDT sessions (guard launches and individually confirmed existing windows);
- unmanaged-session detection (`guard_status`);
- arbitrary broker code off by default;
- run-token-scoped solves and guarded-run audit;
- operator-approved builders with guard-generated approval requests (`request_builder_approval`);
- PyAEDT app identity checks and launch/release auditing;
- fail-closed client configurations and a threat model.

It is a **guard**, not an OS sandbox: same-user shell access can still start AEDT directly. Use OS
isolation (separate account/VM, AppLocker/WDAC) when you need a hard boundary.

## Quick start

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e .
```

Then connect an MCP client to `.\mcp_server.py` (stdio). See
[docs/CLIENTS.md](docs/CLIENTS.md) for DeepSeek Harness and Codex configurations, and
[docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) for the security boundary.

```text
1. check_aedt_installed                     # AEDT / PyAEDT availability
2. guard_status                              # managed vs unmanaged sessions, audit health
3. launch_aedt(non_graphical=True)          # returns managed:true with pid/port
4. connect_to_aedt(port=...) / guarded tools # only this session is served
```

## Use an existing Windows desktop

Keep the AEDT window open. On the regular guard connection, call `guard_status` and identify
the user-selected PID. If it appears in `scan.unmanaged`, use the exact `create_time` from
that row, without rounding. The operator checks the PID in the Windows prompt and confirms
only when the window is idle.

```python
# MCP calls using the selected guard_status row
adopt_aedt_session(pid=row["pid"], expected_create_time=row["create_time"])
read_existing_report(pid=row["pid"])  # list plots in the active design
# Optional export. Use an exact name from the list and a new absolute directory.
read_existing_report(pid=row["pid"], report_name="Gain", format="jpg", output_dir=r"D:\exports\gain-01")
release_adopted_session(pid=row["pid"], expected_create_time=row["create_time"])
```

Wait for successful adoption before reading. If the prompt is cancelled, the solver is busy
or the target cannot be verified, stop and leave the window open. `access=read_only` allows
existing reports (CSV or JPG) and project queries. Verified idle gRPC windows can return
`access=guarded` under the usual project, builder and solve rules. Report reads leave the
active design and project unchanged. [Client instructions](docs/CLIENTS.md#existing-windows)
cover grant lifetime and Aster commands.

## Security controls at a glance

| control | behaviour |
|---|---|
| managed-only attach | the guard accepts registered launches and operator-confirmed windows and refuses unregistered targets |
| unmanaged detection | `guard_status` lists every live `ansysedt.exe` as managed/unmanaged and reports `scan.enforcement` |
| arbitrary code | `run_python_code` / `run_python_script` refused at MCP and worker layers unless a human operator enables them |
| approved builders | `run_approved_builder` executes an operator-allowlisted builder (script hash + typed params + output roots) so agents can run repeated campaigns autonomously without per-run code opt-in |
| approval requests | `request_builder_approval` records the candidate hash and reason. The desktop approver displays the full reason, supports rejection, and keeps a history of manual and automatic decisions. |
| tokens | `AEDT_GUARD_ENFORCE=1` binds run tokens to project/design/setup for the dedicated solve entries; operator-approved builders are vetted code and are not token-enforced |
| audit | launch/release and guarded-run commands land in `guard_audit.jsonl` with enforcement-mode fields |
| identity | PyAEDT app objects are checked against the verified desktop |

## Clients

Fail-closed, ready-to-use configurations live in [`examples/clients/`](examples/clients/):

- **DeepSeek Harness** — installable MCP bundle (`mcp__aedt__*`), global `AGENTS.md` rule and a
  patched AEDT skill;
- **Codex** — `config.toml` with `required = true`, `default_tools_approval_mode = "prompt"`,
  `disabled_tools = ["run_python_code", "run_python_script"]`, plus `AGENTS.md`.

Both clients stop when the guard tools are missing; they never fall back to direct PyAEDT or
`ansysedt.exe`.

## Pending approval requests

When a builder's script hash or parameter schema is not approved, an agent does not need to know
the request JSON format. It calls the non-executing tool:

```python
request_builder_approval(
    builder_id="p0_model",
    candidate_path=r"C:\...\scripts\candidates\p0_model_codex_20261122.py",
    reason="fix half-model port integration line and boundaries",
)
```

The guard computes the candidate SHA-256, reads the old approved hash, writes
`approval_requests/pending/<request_id>.json`, writes the candidate sidecar, and returns the
request id. `run_approved_builder` returns `approval_required` with `next_tool` and a minimal
template when it detects a hash/schema mismatch. Open a request in the desktop approver to review
the candidate and approve or reject it. When enabled, the low-risk scan also checks new
registrations and explains skipped requests in the detail pane. Automatic decisions appear
in the approval history.
See [docs/AI_BUILDER_APPROVAL_REQUEST.md](docs/AI_BUILDER_APPROVAL_REQUEST.md) and
[docs/BUILDERS.md](docs/BUILDERS.md).

For Windows notification-center delivery, register the approver once with pywin32 from the guard
venv; this creates the per-user AUMID/Start-menu shortcut and enables toast delivery:

```powershell
python tools/register_windows_notifications.py --exe "C:\ProgramData\ansys-aedt-mcp\tools\AEDT Builder Approver.exe"
```

The registration writes only HKCU and the current user's Start-menu folder. `--test-notify` verifies
the toast; Focus Assist / Do Not Disturb can still suppress banners.

GUI v13 also shows whether recent approved-builder runs came from the optimisation system:
`优化运行 (N)` lists source (`aster` vs `manual`), campaign, candidate, status and the campaign
completion gate (`PASS` / `未完成`). The guard records optional campaign/candidate provenance
passed by the aster adapter; it does not pass those fields to the builder script. See
[docs/BUILDERS.md](docs/BUILDERS.md#gui-v13-optimisation-provenance-and-completion-gate).

GUI v1.4 adds request supersede/reconciliation, atomic hash+schema approval and an operator toggle
for **低风险自动批准** (off by default; strict static policy, audit-only, not an OS sandbox). See
[docs/BUILDERS.md](docs/BUILDERS.md#request-supersede-and-reconciliation-v1.4).

Use `export_report_image` to export an existing plot by `report_name`. On an idle adopted
window with `access=guarded`, you can also generate temporary plots using `report_specs`
or the `3d`, `e` and `h` presets for the active HFSS design. No solve or builder approval
is needed. See
[docs/BUILDERS.md](docs/BUILDERS.md#native-report-image-export-no-allowlist-approval).

Approval requests now run a mandatory server-side preflight (compile, `run()` argument vs
schema completeness, declared-parameter shape, static risk) and can be waited on once with
`wait_for_builder_approval` instead of polling. Optional per-builder daily budgets prevent
approval churn. See [docs/APPROVAL_POLICY.md](docs/APPROVAL_POLICY.md).

### Batch export without Builder approval

Use `export_saved_results` for one or more files from the same closed HFSS
project. No custom Python, new Builder, automatic approval or debug mode is
required. A batch uses one empty managed desktop and one isolated copy.

```python
export_saved_results(
    port=managed_port,
    project_path=r"C:\sim\archive\Antenna.aedt",
    design_name="Antenna",
    output_dir=r"C:\sim\exports\batch-001",
    exports=[
        {"kind": "variables"},
        {"kind": "step", "objects": ["Patch", "Ground"]},
        {"kind": "touchstone", "setup_name": "Setup1", "sweep_name": "Sweep1"},
        {"kind": "solution_data", "solution": "Setup1 : Sweep1", "expressions": ["S(1,1)"]},
        {"kind": "farfield", "setup_name": "Setup1", "sweep_name": "Sweep1",
         "frequencies_ghz": [14, 16], "cuts": ["sphere_grid", "theta_phi0"]},
    ],
)
```

| Export kind | Inputs |
|---|---|
| `step`, `sat` | Optional list of existing CAD object names in `objects` |
| `variables`, `config`, `preview`, `model_image` | None. Preview requires a stored thumbnail. |
| `field_plot`, `field_image` | Exact saved `plot_name` |
| `report_data`, `report_image` | Exact saved `report_name` |
| `solution_data` | `solution` and `expressions`. Optional report category, context, domain, primary sweep and variations. CSV includes both real and imaginary values. |
| `touchstone` | `setup_name` and `sweep_name` |
| `profile`, `convergence`, `mesh` | `setup_name` |
| `parametric` | `sweep_name` for an Optimetrics sweep |
| `farfield` | `setup_name`, optional `sweep_name`, `frequencies_ghz`, `cuts`, `include_directivity`. Select a sphere with `realized_gain_sphere`. Supply `realized_gain_run_id` and frequencies for a realized gain grid. |

Use a new absolute output directory under an existing directory. Up to 32 exports
share a snapshot. CAD, variables, configuration, preview and model image alone
do not require solved results. Other batches require adjacent saved
`.aedtresults`. Plan for the disk space of the retained copy. Only a completed
`exports.json` certifies that every requested artifact was exported, the snapshot
was closed and the source rechecked. Failed batches may leave diagnostic files.
The receipt does not establish convergence or that the results are current.

For an open design use `export_results`, `export_config`, `screenshot` or
`export_farfield_report`. Select the project and design explicitly. For complex
E/H point samples use `export_saved_fields`. If a proposed new Builder receives
`status="use_export_tool"`, call the suggested tool directly with data. No
candidate code has been approved or run.

### Saved complex HFSS fields

`export_saved_fields` needs no Builder registration, automatic approval or debug mode.
Use a new empty managed AEDT instance and a closed local project with its adjacent
`.aedtresults` directory. The tool creates one new directory under an existing parent.
It opens an isolated copy, samples the saved solution and closes the copy without
saving. It never submits an analysis. A live or ambiguous project lock stops the
export. A stale local lock with a confirmed absent owner is left untouched.

```python
export_saved_fields(
    port=managed_port,
    project_path=r"C:\sim\archive\Antenna.aedt",
    design_name="Antenna",
    solution="Setup1 : Sweep1",
    frequencies_ghz=[14, 16, 18],
    points_mm=[[1, 0, 0], [1, 0, 0.5]],
    output_dir=r"C:\sim\exports\near-001",
)
```

For a larger grid replace `points_mm` with `points_file`, the absolute path of a
`.pts` file with `Unit=mm` on line 1 and one whitespace-separated XYZ triple per line.
Coordinates are global and the HFSS model must use mm. Optional `fields=["E"]` or
`components=["Z"]` select channels. By default the tool exports all 12 real and
imaginary E/H channels at each frequency at 0 degrees. A request can contain up
to 100,000 points, 64 frequencies and 12 million scalar values in total.

Allow disk space for the retained `snapshot/` and field files. Only a completed
`field-export.json` identifies a successful export. It records source fingerprints,
sample counts and SHA-256 digests of the `.pts` and `.fld` files. Supply
`expected_project_sha256` to pin the input project. When an unambiguous saved-field
frequency list exists, missing frequencies are rejected. For example, LastAdaptive
or repeated sweep names can leave `frequency_inventory_checked=false`. In that
case check the saved frequencies separately before attributing results. Retry
failed exports in a new directory. Existing files are never overwritten.

### Custom native report specs (read-only)

For report types beyond the fixed 3D/E/H templates, pass `report_specs` to
`export_report_image`. Each entry supplies the AEDT report fields directly:

```python
export_report_image(
    project_path=...,
    design_name="Trunc_10GHz",
    output_dir=...,
    port=59543,
    report_specs=[{
        "name": "E_full_360",
        "expressions": ["dB(GainTotal)"],
        "report_category": "Far Fields",
        "plot_type": "Radiation Pattern",
        "setup_sweep_name": "Setup1 : LastAdaptive",
        "variations": {"Freq": ["10GHz"], "Phi": ["0deg", "180deg"], "Theta": ["All"]},
        "primary_sweep_variable": "Theta",
        "context": "InfiniteSphere",
    }],
)
```

#### Native trace overlay (copy/paste trace data)

AEDT can combine traces whose primary sweeps differ by copying trace data and
pasting it as static data into the target report. The guard exposes this as
`overlay_specs` on a report spec. For example, an H-plane Phi trace can be
pasted into an E-plane Theta polar report:

```python
report_specs=[{
    "name": "EH_native_overlay",
    "expressions": ["dB(GainTotal)"],
    "report_category": "Far Fields",
    "plot_type": "Radiation Pattern",
    "setup_sweep_name": "Setup1 : LastAdaptive",
    "variations": {"Freq": ["10GHz"], "Phi": ["0deg"], "Theta": ["All"]},
    "primary_sweep_variable": "Theta",
    "context": "InfiniteSphere",
    "overlay_specs": [{
        "name": "EH_native_overlay_H",
        "expressions": ["dB(GainTotal)"],
        "plot_type": "Radiation Pattern",
        "setup_sweep_name": "Setup1 : LastAdaptive",
        "variations": {"Freq": ["10GHz"], "Theta": ["90deg"], "Phi": ["All"]},
        "primary_sweep_variable": "Phi",
        "context": "InfiniteSphere",
    }],
}]
```

#### Equal-brightness overlay: save/reopen before export

`PasteTraces` leaves the imported trace selected; in non-graphical exports the
live base trace can then look dim. To get two equally bright traces, keep the
report, save the project, reopen it, then export the saved report by name:

```python
res = export_report_image(..., report_specs=[...], keep_report=True)
report_name = res["files"]["EH_native_overlay"]["kept_report"]
save_project(...)
disconnect_from_aedt(close_desktop=True, ...)
launch_aedt(...)
open_project(...)
export_report_image(..., report_name=report_name, ...)
```

No re-solve is needed; the report is native and both traces are drawn normally
after the reopen.
The base report keeps its live trace; each overlay is copied with
`CopyTracesData` and pasted with `PasteTraces`, so the exported JPG contains
both curves in one native AEDT report. Temporary reports are deleted afterwards.
This is still read-only: it creates native reports, exports JPGs, and removes
the temporary reports. It never rebuilds, solves, saves or changes geometry.
No builder/allowlist approval is required. Up to 25 specs per call; report
names must be safe filenames.

### Far-field sphere ranges (no approval)

Changing the native infinite-sphere sampling range is a fixed, non-code tool:

```python
set_infinite_sphere(
    project_path=...,
    design_name="Trunc_10GHz",
    theta_start=-180,
    theta_stop=180,
    theta_step=5,
    phi_start=0,
    phi_stop=360,
    phi_step=5,
    port=59543,
)
```

`theta_start=-180` / `theta_stop=180` enables a native full-360 E-plane report.
The tool edits only the named `Radiation/InfiniteSphere` field setup. It
reports `requires_resolve=false`; far-field sampling is post-processing, so no
FEM re-solve is needed. Recreate/export the report to read the new angles.
This is zero-approval and does not require editing a builder.

## Verification

- Run the offline suite from the repository root with `python -m pytest`.
- Approved-builder workflow: [docs/BUILDERS.md](docs/BUILDERS.md).
- Live on AEDT 2026 R1 / PyAEDT 1.10.0: unmanaged attach refused, guard-launched session
  `managed: true`, `run_python_code` refused.
- Download the guard and Windows desktop approver from the [project releases](https://github.com/Hawse1337/ansys-aedt-mcp/releases).

## Enforcement boundary (v1.8.9)

The registry includes guard launches and existing windows confirmed by their operator.
`guard_status` lists every live `ansysedt.exe` as managed or unmanaged, and every
MCP worker call is appended to a best-effort audit log. This turns a silent bypass into a visible,
refused action:

- managed-only attach (`AEDT_MCP_ALLOW_UNMANAGED=1` is a human-only escape hatch);
- unmanaged AEDT detection in `guard_status` / `check_aedt_status`;
- best-effort per-command audit at `<state>\guard_audit.jsonl` (MCP worker-call path; launch
  readiness is recorded in the managed-session registry, not this log);
- `run_python_code` / `run_python_script` refused by default (operator opt-in
  `AEDT_MCP_ALLOW_ARBITRARY_CODE=1`), because arbitrary broker code can forge managed records.

The guard is still **not an OS sandbox**: a same-user shell can launch AEDT directly. Read
[docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) before relying on it for access control, and use
[docs/CLIENTS.md](docs/CLIENTS.md) to wire DeepSeek Harness or Codex with the fail-closed rule.

## Architecture

```text
Codex -> FastMCP stdio server -> external PyAEDT broker -> explicit AEDT PID or gRPC port
```

No MCP script, socket server, extension, or background thread runs inside AEDT. Each selected target has an external broker. The broker reuses a PyAEDT connection for gRPC or a registered Windows COM object for a read-only desktop without gRPC. Detaching from gRPC uses `release_desktop(close_projects=False, close_on_exit=False)`.

This lifecycle is required for AEDT 2026 R1 gRPC sessions: ending the PyAEDT client after every command also ends that session's gRPC listener. Keeping the connection in an external broker avoids rebuilding AEDT for each tool call without leaving Toolkit/Automation code running in AEDT.

On Windows, the close watcher is disabled for operator-adopted windows. For a guard launch, the broker watches only its target AEDT process. If the AEDT busy dialog appears, or the main window changes from visible to closed, the broker interprets that as an explicit user close request and calls AEDT `QuitApplication()` through the existing PyAEDT session. The broker then exits. This prevents a connected broker from leaving a hidden AEDT process behind.

## Install

Use Python 3.12 or newer:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e .
```

This guard pins [PyAEDT 1.12.0](https://github.com/ansys/pyaedt/releases/tag/v1.12.0). Set `AEDT_INSTALL_DIR` to the directory containing `ansysedt.exe` when using `launch_aedt`. Keep the [official MCP](https://github.com/ansys/pyaedt-mcp/releases/tag/v0.6.3) in a separate environment. Both distributions use the same package name. Use the guard for approved workflows.

## Parallel simulation

Open **仿真调度** in the Windows approver with **Ctrl+4**. The initial policy admits one job at a time. Set memory headroom, estimated memory per job, CPU threshold, default cores and a concurrency cap within your license, then select **允许并发** and **应用设置**. **暂停新任务** stops admission without interrupting running work.

Use `get_resource_status` to check available slots, current memory pressure and the five-second forecast. On Windows the scheduler uses the lower of available physical memory and remaining system commit when both are available. It limits new starts as memory runs low and pauses them if the forecast reaches the reserve. An AI client can also call `protect_resources(reason)` to hold new work for 30–600 seconds (default 120). Select **仅解除 AI 暂停** to clear just that hold.

A clean stop requires measured headroom at or below the lower of 4% of physical RAM and 16 GiB. If `eligible_stop` identifies the intended solve, the client can pass its current `ticket` as `stop_ticket` to `protect_resources`. Only the latest eligible solve on a dedicated, headless MCP desktop in the same Windows user session qualifies. The monitor never stops a solve automatically. Check solver status after a `requested` response. On AEDT 2023 R1, if native solver activity or clean stop support cannot be verified, protection is limited to controlling new starts.

For a guarded HFSS sweep, set `frequency_distribution="serial"` and omit `num_cores` and `num_gpus` in both `execution_policy` and the submission. Leave `num_tasks` unset or set it to `1`. With concurrency enabled, the scheduler assigns available CPU cores at startup. HFSS still solves one frequency at a time with one CPU-only task. With concurrency off, this configuration keeps its one-core default. Set `num_cores` to request a fixed count.

Use one dedicated, empty managed desktop per worker and separate working copies. Aster supports `search screen ... --parallel-pids PID1 PID2`. See [resource scheduling](docs/RESOURCE_SCHEDULING.md) for policy scope, recovery and the separate official MCP installation.

## MCP Configuration

Use `examples/mcp_config.example.json` and replace `<repo>` with this directory's absolute path.

## Explicit Targeting

There is no implicit AEDT session.

1. Call `check_aedt_installed` and `check_aedt_status`.
2. Check `guard_status`. Use `connect_to_aedt` for a registered target, `adopt_aedt_session` for a user-selected window, or `launch_aedt` for a new session.
3. Choose one PID or one gRPC port.
4. Pass exactly one of `pid` or `port` to every targeted tool.

The server never chooses the newest or foreground AEDT window. A successful probe records the returned PID and port as aliases for the same broker, so either explicit identifier continues to address that same session.

## Lifecycle

- `connect_to_aedt` or `check_aedt_connection` opens the broker on first use and probes the selected desktop.
- Project and analysis tools reuse that broker.
- `disconnect_from_aedt` can close a guard launch. `release_connection` always keeps AEDT open.
- MCP shutdown and broker stdin EOF also release all connections.
- Closing a watched guard-launched window triggers `QuitApplication()` and terminates that target's broker.
- A timeout terminates the broker and leaves the AEDT process running.

For an MCP-launched session, use the PID/port returned by `launch_aedt`. For a user-opened window, [request explicit adoption](#use-an-existing-windows-desktop) and revoke it with `release_adopted_session`.

## Tools

Official PyAEDT MCP-compatible names:

- Lifecycle and diagnostics: `check_aedt_installed`, `check_aedt_status`, `launch_aedt`, `connect_to_aedt`, `disconnect_from_aedt`, `clear_aedt`, and `get_pyaedt_logs`.
- Projects and designs: `list_projects`, `list_designs`, `open_project`, `save_project`, and `create_design`.
- Automation: `run_python_code` and `run_python_script` (refused by default; an operator can
  enable them for a supervised session — autonomous agents must use the dedicated tools).
- Simulation and evidence: `validate_design`, `analyze_design`, `export_results`, `export_config`, `get_model_info`, `screenshot`, and `get_guidelines_for`.

`create_design` supports `Hfss`, `Maxwell2d`, `Maxwell3d`, `Q3d`, `Q2d`, `Icepak`, `Circuit`, `TwinBuilder`, `Mechanical`, `Emit`, `RMXprt`, and `Hfss3dLayout`.

Local extensions retained from this MCP:

- `list_aedt_sessions`, `check_aedt_connection`, and `release_connection` expose explicit-target broker control.
- `get_project_info` and `close_projects` provide structured project inspection and scoped cleanup.
- `create_hfss_design`, `start_analysis`, and `get_analysis_status` preserve the original HFSS workflow.
- `build_wr90_waveguide` builds, validates, solves, and exports the dedicated WR-90 TE10 case.
- `request_builder_approval` creates an operator approval request for a changed builder candidate
  without executing AEDT or editing the allowlist.

## Dedicated Maxwell tools

The standard MCP server registers 76 tools. The 15 `maxwell_*` tools cover coil terminals, windings and links, current excitations, rotational/translational motion bands, force/torque, eddy effects, setup creation, local mesh operations, design readback, activity, numerical results and field plots. Each requires explicit `project_name`, `design_name` and one `pid`/`port`.

See [Maxwell tools, parameters, examples and verification limits](MAXWELL_TOOLS.md) and the [offline/live verification record](MAXWELL_VALIDATION.md). Restart the MCP server and refresh the client's tool list after updating; the existing AEDT window can remain open. Motion tools assign an existing band and do not construct or validate enclosing geometry. Motor transient behavior, mesh/time-step convergence and engineering conclusions require separate validation.

## Icepak example

1. Connect with an explicit `pid` or `port`.
2. Call `create_design(app_type="Icepak", project_name="Cooling", design_name="BoardThermal")`.
3. Use the dedicated design/setup tools for Icepak geometry, materials, sources, openings, fans, mesh operations, monitors, and setup creation; `run_python_code` is refused by default.
4. Call `validate_design`, then `analyze_design`.
5. Confirm solver state and inspect logs, monitor stabilization, maximum temperature, mass-flow conservation, heat balance, mesh/convergence data, and plots.

`analyze_design` is non-blocking for a design-level solve. A returned `started=true` is submission evidence, not proof of solver completion or engineering validity.

For Icepak, `analyze_design` defaults to `icepak_safe_mode=true` when no custom ACF file is supplied. This reliability mode submits one core, disables GPU allocation and automatic DSO settings, and returns both `requested_resources` and `effective_resources`. Set `icepak_safe_mode=false` only after validating the intended parallel configuration on the target AEDT installation; a caller-supplied `acf_file` also takes precedence over safe mode.

For solved Icepak designs, `export_results(export_type="convergence")` exports the residual monitor history from the native `.sd` result files to CSV. `export_results(export_type="mesh")` exports a solution profile and derives node, face, cell, and normal-completion evidence into CSV. The response records `export_method`, source file, and parsed details. These Icepak-specific paths avoid the generic `ExportConvergence` and `ExportMeshStats` calls that are unavailable in some AEDT releases.

Resources `aedt://status` and `aedt://agent-instructions` never attach implicitly.

## Approval workflow (2026-11-24)

- `request_builder_approval` runs server-side preflight before writing a request: compile,
  `run()` coverage, parameter schema and static risk.
- A new request supersedes older pending requests for the same builder; `already_approved` is
  returned when the allowlist already matches.
- `wait_for_builder_approval` does a single wait. On timeout, park the task; do not poll in a loop.
- Approval applies the script hash and missing schema entries atomically. Explicit
  `min`/`max`/`default`/`required` declarations win over inferred schema.
- `approval_budget_per_day` is an optional hard cap. `approval_churn` warns on repeated incremental
  requests; `approval_churn_limit` is an optional hard cap (see `docs/APPROVAL_POLICY.md`).
- First registration of a brand-new builder uses `request_type="new_builder"`, complete `new_params`,
  absolute `output_roots` and optional `targets`. The desktop approver can register eligible requests
  through [low-risk automatic approval](docs/BUILDERS.md#low-risk-automatic-approval).
- `ff_step_deg` (or an equivalent native-sampling parameter) must be approved once; changing its
  value afterwards is a normal builder run, not a new approval.

## Report images and native evidence

`export_report_image` is a fixed, read-only tool and needs no builder approval. It can export a saved
report by `report_name` or create native 3D / E-plane / H-plane images. It cannot turn 10-degree
solved far-field data into true 5-degree data; the builder's infinite-sphere sampling must be set
before the solve. `export_report_image` never saves the project or changes geometry.

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

Current offline record: **525 passed, 1 skipped, 118 subtests** (2026-11-25). Live AEDT acceptance
remains separate; an API success is submission evidence, not convergence proof.
## Remove Legacy Toolbar

The old `Start AEDT MCP Bridge` and `Stop AEDT MCP Bridge` buttons are not used. Remove only those known entries with:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\remove_legacy_aedt_mcp_toolbar.ps1" -AedtRoot "G:\ANSYS206\ANSYS Inc\v261\AnsysEM"
```

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\scripts\run_live_acceptance.ps1 -Mode both
```

Live acceptance covers explicit PID and port targeting, repeated commands on one broker, disposable HFSS project save, and normal AEDT close while the broker is still connected. It fails if the "being used by another application, script or extension wizard" dialog appears.







