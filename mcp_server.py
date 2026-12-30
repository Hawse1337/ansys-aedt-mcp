#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import hashlib
import math
from functools import wraps
import json
import subprocess
import sys
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

from aedt_guard import (
    SpecError,
    Store,
    evaluate as guard_evaluate,
    hard_metrics,
    load_spec,
    new_spec,
    resolve_frequencies,
    resolve_solver_settings,
    save_spec,
    task_context,
    update_spec,
)
from aedt_guard import managed as managed_sessions
from aedt_guard.archive import (
    commit_best,
    default_objectives,
    is_feasible,
    pareto_front,
    rank,
    read_best,
)
from aedt_guard.audit import summarize as audit_summary
from aedt_guard.resources import Lease, ResourceBusy, acquire_async, resource_status
from aedt_guard.sim import CampaignRunner, hard_results, named_metrics
from guard_file_lock import file_lock
from aedt_guard.saved_results import ExportBatch, FarFieldExport, parse_batch
from aedt_guard.tokens import TokenError, issue_token, revoke_token, validate_setup_scope
from aedt_guard.daemon import DaemonPaths, RunDaemon, TERMINAL_STATUSES, spec_digest
from aedt_guidelines import get_guidelines
from aedt_installation import check_aedt_installation
from aedt_launcher import AedtLauncher
from aedt_target import AedtTarget
from session_discovery import SessionDiscovery
from worker_client import (
    WorkerClient,
    WorkerProcessError,
    WorkerProtocolOutputError,
    WorkerRemoteError,
    WorkerTimeoutError,
)
from maxwell_tools import register_maxwell_tools

AEDTAppType = Literal[
    "Hfss",
    "Maxwell2d",
    "Maxwell3d",
    "Q3d",
    "Q2d",
    "Icepak",
    "Circuit",
    "TwinBuilder",
    "Mechanical",
    "Emit",
    "RMXprt",
    "Hfss3dLayout",
]
GuidelinesContent = Literal[
    "workflow",
    "hfss",
    "maxwell",
    "icepak",
    "circuit",
    "geometry",
    "mesh",
    "boundaries",
    "postprocessing",
    "parametric",
]


INSTRUCTIONS = """Control Ansys Electronics Desktop through external PyAEDT brokers.

Call check_aedt_installed and check_aedt_status first. Every operation that
touches AEDT requires exactly one explicit PID or gRPC port; there is no implicit
or automatic session target. Prefer the gRPC port returned by launch_aedt for
MCP-launched sessions. The official PyAEDT-style tools support HFSS, Maxwell,
Icepak, Q2D/Q3D, Circuit, Twin Builder, Mechanical, Emit, RMxprt, and HFSS 3D
Layout. Each target reuses one external broker. Call disconnect_from_aedt or
release_connection when finished; MCP shutdown also releases PyAEDT.
For Maxwell, use the maxwell_* tools with explicit project_name/design_name.
Create geometry first, assign coils, create a winding, then link named coils.
Motion tools assign an existing enclosing band in a magnetic Transient design.
Validate before analyze_design. API acceptance, cached properties, existing
results, and desktop idle state are not proof of latest-solve completion.

GUARD POLICY (fail closed):
- For a user-selected, already-open AEDT window, check guard_status. If unmanaged, offer
  adopt_aedt_session(pid, expected_create_time=scan entry's create_time). The operator
  confirms the exact PID in Windows. Never choose an arbitrary window or restart it.
  If refused or busy, stop. Do not bypass the guard or change its settings.
- Use read_existing_report to list or export plots on the current design without
  reopening a project or solving. A read_only adoption cannot change a model.
- Do not launch ansysedt.exe, import PyAEDT, edit .aedt files, or work around a refusal.
- Never set AEDT_MCP_ALLOW_UNMANAGED, AEDT_ALLOW_UNGUARDED, AEDT_MCP_ALLOW_ARBITRARY_CODE,
  AEDT_GUARD_ALLOW_CREATE, AEDT_GUARD_ATTACH_OPEN or AEDT_GUARD_SEARCH_DIRS yourself; those
  are human operator decisions in the client configuration, not autonomous defaults.
- Call guard_status before a measured run; report scan.unmanaged and scan.enforcement.
- Check get_resource_status before dispatch and while parallel solves are active.
  Pause new work via protect_resources(reason) if memory is falling rapidly.
  Only during measured critical pressure, if authorized, use the fresh
  eligible_stop.ticket to request a clean stop of your latest dedicated solve.
  Check the outcome. Never substitute abort_analysis, a PID, or a process kill.
- Use export_saved_results for read-only HFSS export batches (CAD, settings, images,
  field plots, tables, S parameters, mesh, convergence, far fields). Use export_saved_fields
  for E/H point samples. For open designs use export_results, export_farfield_report,
  export_report_image, export_config or screenshot. No Builder or debug mode is needed.
  Supply sampling grids and variations as data. Never request Builder approval for an
  export these tools support. Missing saved data does not authorize a new solve.
- For repeated modelling runs, prefer run_approved_builder: the operator-approved builder and
  typed parameters are the autonomous path; it does not require per-run arbitrary-code opt-in.
- Do not edit the builder allowlist or builder scripts; that is an operator decision.
- Do not change antenna geometry or project structure without explicit user approval.
"""

DEBUG_INSTRUCTIONS = """AEDT debug MCP for experiments with dedicated AEDT tools.
Check guard_status for availability and the workspace path. Launch your own AEDT
through this server and target only its PID or port. Copy projects into the debug
workspace before opening them and keep outputs there. Validate before solving.
Dedicated analysis tools do not require a campaign token in this mode. Builder
approval, campaign administration and arbitrary Python are not available here.
Turning debug off refuses new work without stopping a submitted solve.
"""

DEBUG_TOOLS = frozenset({
    "guard_status", "get_resource_status", "list_aedt_sessions", "check_aedt_installed", "check_aedt_status",
    "launch_aedt", "connect_to_aedt", "disconnect_from_aedt", "check_aedt_connection",
    "release_connection", "get_pyaedt_logs", "list_projects", "list_designs", "open_project",
    "create_design", "get_project_info", "close_projects", "create_hfss_design", "save_project",
    "validate_design", "analyze_design", "export_results", "screenshot", "export_config",
    "clear_aedt", "get_model_info", "get_guidelines_for", "start_analysis",
    "get_analysis_status", "build_wr90_waveguide", "abort_analysis", "preflight_design",
    "finalize_solve", "export_farfield_report", "set_infinite_sphere", "export_report_image",
    "export_saved_fields", "export_saved_results", "wait_for_solve", "verify_artifacts",
    "maxwell_assign_coil", "maxwell_assign_winding", "maxwell_add_winding_coils",
    "maxwell_assign_current", "maxwell_assign_rotate_motion", "maxwell_assign_translate_motion",
    "maxwell_assign_force", "maxwell_assign_torque", "maxwell_set_eddy_effects",
    "maxwell_create_setup", "maxwell_assign_length_mesh", "maxwell_get_design_info",
    "maxwell_get_analysis_status", "maxwell_get_solution_data", "maxwell_create_field_plot",
})


class AedtMCP(FastMCP):
    operator_debug = False

    async def list_tools(self):
        tools = await super().list_tools()
        if self.operator_debug:
            return [tool for tool in tools if tool.name in DEBUG_TOOLS]
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        if not self.operator_debug or name == "guard_status":
            return await super().call_tool(name, arguments)

        from aedt_debug_mode import constrain_debug_paths, debug_mode_enabled, debug_workspace

        if name not in DEBUG_TOOLS:
            raise ValueError(f"Tool {name} is unavailable through AEDT debug MCP")
        if not debug_mode_enabled():
            raise ValueError("AEDT debug mode is off. Enable it in the desktop approver first.")

        arguments = dict(arguments)
        if name == "launch_aedt" and arguments.get("install_dir"):
            raise ValueError("AEDT debug MCP uses the AEDT installation configured by the operator")
        if name != "launch_aedt" and any(arguments.get(key) is not None for key in ("pid", "port")):
            target = _target(arguments.get("pid"), arguments.get("port"))
            if not await asyncio.to_thread(managed_sessions.is_managed, **{target.kind: target.value}):
                raise ValueError("The selected AEDT session was not launched by this debug MCP")
        if "machine" in arguments and str(arguments["machine"]).lower() not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("AEDT debug MCP supports only local execution")

        if name == "create_design" and not arguments.get("project_name"):
            arguments["project_name"] = str(debug_workspace() / f"Project-{uuid.uuid4().hex}.aedt")
        if name == "build_wr90_waveguide" and not str(arguments.get("output_dir") or "").strip():
            arguments["output_dir"] = str(debug_workspace() / "WR90_Waveguide")
        expected_suffixes = None
        if name == "screenshot":
            path = Path(arguments.get("path") or "screenshot.jpg")
            suffixes = {".jpg", ".jpeg"}
            arguments["path"] = str(path if path.suffix.lower() in suffixes else path.with_suffix(".jpg"))
            arguments["open_viewer"] = False
            expected_suffixes = ("path", suffixes)
        elif name == "export_config" and arguments.get("output"):
            path = Path(arguments["output"])
            arguments["output"] = str(path if path.suffix.lower() == ".json" else path.with_suffix(".json"))
            expected_suffixes = ("output", {".json"})
        elif name == "save_project":
            expected_suffixes = ("save_as" if arguments.get("save_as") else "path", {".aedt"})
        arguments = constrain_debug_paths(arguments)
        if expected_suffixes:
            key, suffixes = expected_suffixes
            destination = arguments.get(key)
            if destination and Path(destination).suffix.lower() not in suffixes:
                raise ValueError(f"Use an explicit {' or '.join(sorted(suffixes))} file for {key}")
        return await super().call_tool(name, arguments)


_DEBUG_REQUESTED = __name__ == "__main__" and "--debug" in sys.argv[1:]
mcp = AedtMCP(
    "ansys-aedt-mcp-debug" if _DEBUG_REQUESTED else "ansys-aedt-mcp-server",
    instructions=DEBUG_INSTRUCTIONS if _DEBUG_REQUESTED else INSTRUCTIONS,
)
worker_client = WorkerClient()
session_discovery = SessionDiscovery(worker_client=worker_client)
aedt_launcher = AedtLauncher(worker_client=worker_client)


GUARD_AUDIT_NAME = "guard_audit.jsonl"
ARBITRARY_CODE_ENV = "AEDT_MCP_ALLOW_ARBITRARY_CODE"
_TRUE_VALUES = {"1", "true", "yes", "on"}


def _arbitrary_code_allowed() -> bool:
    """Arbitrary code execution is disabled unless the operator opts in."""
    return os.environ.get(ARBITRARY_CODE_ENV, "").strip().lower() in _TRUE_VALUES


def _refuse_arbitrary_code(command: str, *, pid: int | None, port: int | None) -> dict[str, Any]:
    _audit_worker_call(command, pid=pid, port=port, arguments={}, outcome="refused",
                       detail="arbitrary code disabled by default")
    return {
        "refused": True,
        "command": command,
        "reason": (
            "run_python_code/run_python_script execute arbitrary Python inside the AEDT "
            "broker and can forge managed-session records or attach to unmanaged sessions. "
            "They are disabled by default; use the dedicated tools for geometry, projects "
            "and solves."
        ),
        "note": "a human operator can enable this in the guard configuration; autonomous agents must not",
    }




def _audit_worker_call(
    command: str,
    *,
    pid: int | None,
    port: int | None,
    arguments: dict[str, Any] | None,
    outcome: str,
    detail: str = "",
) -> None:
    """Append one JSONL line per worker command; failures never break the command."""
    try:
        digest = hashlib.sha256(
            json.dumps(arguments or {}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        record = {
            "at_utc": datetime.now(timezone.utc).isoformat(),
            "command": command,
            "pid": pid,
            "port": port,
            "allowed": outcome == "allowed",
            "outcome": outcome,
            "arguments_sha256": digest,
            "enforcement_enabled": os.environ.get("AEDT_GUARD_ENFORCE", "").strip().lower()
            in {"1", "true", "yes", "on"},
            "allow_unmanaged": managed_sessions.allow_unmanaged(),
            "arbitrary_code_allowed": _arbitrary_code_allowed(),
            "detail": str(detail)[:500],
        }
        target = managed_sessions.state_dir() / GUARD_AUDIT_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - audit must be best effort
        pass


def _reject_guard_state_path(path: str | None, label: str) -> None:
    """Refuse tool output paths that would overwrite guard state or audit files."""
    if not path:
        return
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return
    state = managed_sessions.state_dir().resolve()
    from aedt_guard.resources import resource_directory
    resource_dir = resource_directory().resolve()
    if (resolved == state or state in resolved.parents or resolved == resource_dir
            or resource_dir in resolved.parents):
        raise ValueError(
            "%s path must not be inside the guard state directory (%s)" % (label, state)
        )


def _audit_health() -> dict[str, Any]:
    path = managed_sessions.state_dir() / GUARD_AUDIT_NAME
    try:
        stat = path.stat()
    except OSError:
        return {"path": str(path), "exists": False, "bytes": 0}
    return {"path": str(path), "exists": True, "bytes": stat.st_size,
            "modified_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()}


def _target(pid: int | None, port: int | None) -> AedtTarget:
    return AedtTarget.from_values(pid=pid, port=port)


async def _worker_call(
    command: str,
    *,
    pid: int | None,
    port: int | None,
    arguments: dict[str, Any] | None = None,
    timeout: float | None = None,
    detail: str = "",
) -> dict[str, Any]:
    target = _target(pid, port)
    try:
        result = await worker_client.execute_async(
            target,
            command,
            arguments or {},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - audited then re-raised
        _audit_worker_call(command, pid=pid, port=port, arguments=arguments,
                           outcome="refused",
                           detail=(detail + " | " if detail else "")
                           + "%s: %s" % (type(exc).__name__, exc))
        raise
    _audit_worker_call(command, pid=pid, port=port, arguments=arguments,
                       outcome="allowed", detail=detail)
    if not isinstance(result, dict):
        raise TypeError(f"AEDT worker command {command} returned a non-object result")
    return result


def _visible_sessions() -> list[dict[str, Any]]:
    if not mcp.operator_debug:
        return session_discovery.list_sessions()
    sessions = []
    for record in managed_sessions.list_managed(prune_dead=False):
        if record.get("verified") is not True:
            continue
        port = record.get("port")
        sessions.append({
            "pid": record["pid"],
            "version": record.get("version"),
            "configured_grpc_port": port,
            "listening_ports": [port] if port and managed_sessions.is_managed(port=port) else [],
        })
    return sessions


@mcp.tool()
async def get_resource_status() -> dict[str, Any]:
    """Read local capacity, memory_pressure, ai_hold and eligible_stop without attaching."""
    return await asyncio.to_thread(resource_status)


@mcp.tool()
async def protect_resources(reason: str, duration_s: int = 120, stop_ticket: str = "") -> dict[str, Any]:
    """Temporarily hold new jobs (30–600s). No policy edits or automatic cancellation.

    Only during critical measured memory pressure, pass the current eligible_stop.ticket
    from get_resource_status to request one clean stop of your latest dedicated solve.
    A request can lose progress. Acknowledgement does not prove the solver has exited.
    Never substitute a PID, an older ticket or a generic abort if refused.
    """
    from aedt_guard.intervention import protect_resources as protect
    return await asyncio.to_thread(protect, reason, duration_s, stop_ticket)


@mcp.tool()
async def list_aedt_sessions() -> dict[str, Any]:
    """List available AEDT processes and listener ports without attaching."""
    sessions = await asyncio.to_thread(_visible_sessions)
    return {"sessions": sessions, "selection_required": True}


@mcp.tool()
async def check_aedt_installed() -> dict[str, Any]:
    """Check local AEDT and PyAEDT installations without starting AEDT."""
    # PyAEDT's Windows installation discovery may touch thread-affine registry
    # state, so keep this short read-only probe on the MCP request thread.
    return check_aedt_installation()


@mcp.tool()
async def check_aedt_status(
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Discover AEDT sessions, or probe one explicitly selected target."""
    if pid is None and port is None:
        sessions = await asyncio.to_thread(_visible_sessions)
        if mcp.operator_debug:
            return {"connected": False, "sessions": sessions, "session_count": len(sessions),
                    "selection_required": bool(sessions), "mode": "debug"}
        return {
            "connected": False,
            "sessions": sessions,
            "session_count": len(sessions),
            "selection_required": bool(sessions),
            "guard": await asyncio.to_thread(managed_sessions.scan_aedt_processes),
        }
    return await _worker_call("ping", pid=pid, port=port, timeout=timeout)


@mcp.tool()
async def guard_status() -> dict[str, Any]:
    """Report managed windows and the PID/create_time required for explicit adoption."""
    if mcp.operator_debug:
        from aedt_debug_mode import debug_mode_enabled, debug_workspace

        return {
            "guard": "ansys-aedt-mcp",
            "mode": "debug",
            "debug_enabled": debug_mode_enabled(),
            "workspace": str(debug_workspace()),
            "sessions": await asyncio.to_thread(_visible_sessions),
            "enforcement_enabled": False,
            "allow_unmanaged": False,
            "arbitrary_code_allowed": False,
        }
    scan = await asyncio.to_thread(managed_sessions.scan_aedt_processes)
    try:
        from aedt_guard.builders import allowlist_path, load_allowlist

        path = allowlist_path()
        try:
            allowlist = load_allowlist(path)
            from aedt_guard.builders import writable_by_current_user

            scripts = []
            for builder_id, entry in allowlist["builders"].items():
                script = entry.get("script") if isinstance(entry, dict) else None
                if isinstance(script, str):
                    scripts.append({
                        "builder_id": builder_id,
                        "script": script,
                        "writable_by_current_user": writable_by_current_user(script),
                    })
            builders = {
                "allowlist": str(path),
                "exists": True,
                "ids": sorted(allowlist["builders"]),
                "allowlist_writable_by_current_user": writable_by_current_user(path),
                "scripts": scripts[:50],
                "warning": "allowlist/scripts are same-user integrity controls, not an OS sandbox",
            }
        except Exception as exc:  # noqa: BLE001
            builders = {
                "allowlist": str(path),
                "exists": path.exists(),
                "error": str(exc)[:300],
                "warning": "allowlist unavailable; run_approved_builder will refuse",
            }
    except Exception:  # noqa: BLE001 - status must not fail
        builders = {"warning": "builder allowlist status unavailable"}
    return {
        "guard": "ansys-aedt-mcp",
        "allow_unmanaged": managed_sessions.allow_unmanaged(),
        "enforcement_enabled": os.environ.get("AEDT_GUARD_ENFORCE", "").strip().lower()
        in {"1", "true", "yes", "on"},
        "allow_unguarded": os.environ.get("AEDT_ALLOW_UNGUARDED", "").strip().lower()
        in {"1", "true", "yes", "on"},
        "arbitrary_code_allowed": _arbitrary_code_allowed(),
        "managed_sessions": await asyncio.to_thread(
            managed_sessions.list_managed, prune_dead=False
        ),
        "scan": scan,
        "existing_window": {
            "tool": "adopt_aedt_session", "requires_operator_confirmation": True,
            "instructions": "Use the user-selected unmanaged PID and its create_time as "
                            "expected_create_time. Keep the existing window open. "
                            "Use read_existing_report for its current plots.",
        },
        "audit": _audit_health(),
        "state_dir": str(managed_sessions.state_dir()),
        "builders": builders,
    }


@mcp.tool()
async def launch_aedt(
    version: str | None = None,
    non_graphical: bool = False,
    confirm_new_session: bool | None = None,
    application: AEDTAppType | None = None,
    port: int = 0,
    install_dir: str = "",
    timeout: float | None = None,
) -> dict[str, Any]:
    """Launch an AEDT gRPC session, optionally opening a solver application."""
    sessions = await asyncio.to_thread(_visible_sessions)
    if sessions and confirm_new_session is False:
        return {
            "launched": False,
            "confirmation_required": True,
            "message": (
                "AEDT is already running. Select an existing PID/port, or call "
                "launch_aedt again with confirm_new_session=true."
            ),
            "sessions": sessions,
        }
    configured_version = os.environ.get("AEDT_VERSION") if mcp.operator_debug else None
    selected_version = version or configured_version or "2026.1"
    try:
        result = await asyncio.to_thread(
            aedt_launcher.launch,
            version=selected_version,
            port=port,
            install_dir=install_dir or None,
            non_graphical=non_graphical,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - audited then re-raised
        _audit_worker_call("launch_aedt", pid=None, port=port, arguments={},
                           outcome="refused", detail="%s: %s" % (type(exc).__name__, exc))
        raise
    managed_ok = False
    try:
        managed_sessions.record_launch(
            pid=int(result["pid"]),
            port=int(result["port"]) if result.get("port") else None,
            version=selected_version,
            non_graphical=result.get("non_graphical", False) if result.get("recovered") else non_graphical,
            source="mcp.launch_aedt",
            dedicated=(not mcp.operator_debug and non_graphical and not result.get("recovered")
                       and result.get("non_graphical") is True),
        )
        managed_sessions.mark_verified(pid=int(result["pid"]))
        managed_ok = managed_sessions.is_managed(pid=int(result["pid"]))
    except Exception:  # noqa: BLE001 - report the bookkeeping failure instead of hiding it
        managed_ok = False
    result["launched"] = True
    result["managed"] = managed_ok
    _audit_worker_call("launch_aedt", pid=int(result.get("pid") or 0) or None,
                       port=int(result.get("port") or 0) or None, arguments={},
                       outcome="allowed" if managed_ok else "failed",
                       detail="managed" if managed_ok else "bookkeeping failed")
    if application:
        application_args = {"app_type": application}
        if mcp.operator_debug:
            from aedt_debug_mode import constrain_debug_paths, debug_workspace

            application_args["project_name"] = str(debug_workspace() / f"Project-{uuid.uuid4().hex}.aedt")
            application_args = constrain_debug_paths(application_args)
        result["application"] = await _worker_call(
            "create_design",
            pid=None,
            port=int(result["port"]),
            arguments=application_args,
            timeout=timeout,
        )
    return result


@mcp.tool()
async def adopt_aedt_session(
    pid: int, expected_create_time: float, grpc_port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Request Windows confirmation for one user-selected, idle, existing AEDT window.

    Copy the exact PID and create_time from guard_status. Do not launch or restart
    AEDT. A port hint is only needed for ambiguous local listeners. The grant
    belongs to this user and exact process until release_adopted_session or exit.
    For read_only use read_existing_report, screenshot or project queries.
    """
    if mcp.operator_debug:
        raise ValueError("Debug sessions cannot adopt existing windows")
    return await _worker_call(
        "adopt_aedt_session", pid=pid, port=None,
        arguments={"expected_create_time": expected_create_time, "grpc_port": grpc_port},
        timeout=timeout, detail="Operator confirmation required for existing window",
    )


@mcp.tool()
async def release_adopted_session(pid: int, expected_create_time: float) -> dict[str, Any]:
    """End a window grant without closing AEDT, its projects or stopping a solver."""
    from aedt_guard.adoption import forget

    if mcp.operator_debug:
        raise ValueError("Debug sessions cannot release adopted windows")
    target = _target(pid, None)
    args = {"expected_create_time": expected_create_time}
    try:
        released = await asyncio.to_thread(forget, pid, expected_create_time)
    except Exception as exc:
        _audit_worker_call("release_adopted_session", pid=pid, port=None, arguments=args,
                           outcome="refused", detail=str(exc))
        raise
    _audit_worker_call("release_adopted_session", pid=pid, port=None, arguments=args,
                       outcome="allowed", detail=f"released={released}")
    result = {"released": released, "pid": pid, "closed_desktop": False}
    if released:
        _stop_solve_monitor(target)
        try:
            await worker_client.release_async(target)
        except Exception as exc:
            result["broker_release_warning"] = str(exc)[:300]
    return result


@mcp.tool()
async def read_existing_report(
    project_name: str | None = None, design_name: str | None = None,
    report_name: str | None = None, output_dir: str | None = None,
    format: Literal["csv", "jpg"] = "csv", pid: int | None = None, port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """List existing reports in the current design, or export one by name to CSV or JPG.

    Use a new absolute output directory for export. Never opens another project,
    activates another design, creates reports, saves the project or solves.
    """
    _reject_guard_state_path(output_dir, "report output")
    return await _worker_call(
        "read_existing_report", pid=pid, port=port, timeout=timeout,
        arguments={"project_name": project_name, "design_name": design_name,
                   "report_name": report_name, "output_dir": output_dir, "format": format},
    )


@mcp.tool()
async def connect_to_aedt(
    pid: int | None = None,
    port: int | None = None,
    machine: str = "localhost",
    version: str | None = None,
    non_graphical: bool = True,
    project_name: str | None = None,
    design_name: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Connect to a managed PID or port. For a manual window use adopt_aedt_session first."""
    if machine.lower() not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(
            "this explicit-target AEDT MCP currently supports local sessions only"
        )
    return await _worker_call(
        "connect_to_aedt",
        pid=pid,
        port=port,
        arguments={
            "machine": machine,
            "version": version,
            "non_graphical": non_graphical,
            "project_name": project_name,
            "design_name": design_name,
        },
        timeout=timeout,
    )


@mcp.tool()
async def disconnect_from_aedt(
    pid: int | None = None,
    port: int | None = None,
    close_projects: bool = False,
    close_desktop: bool | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Disconnect one broker, explicitly choosing whether AEDT should close."""
    if close_desktop is None:
        return {
            "disconnected": False,
            "choice_required": True,
            "message": (
                "Set close_desktop=false to keep AEDT open or true to close it."
            ),
        }
    target = _target(pid, port)
    _stop_solve_monitor(target)
    result = await _worker_call(
        "disconnect_from_aedt",
        pid=pid,
        port=port,
        arguments={
            "close_projects": close_projects,
            "close_desktop": close_desktop,
        },
        timeout=timeout,
    )
    await worker_client.release_async(target, timeout=timeout)
    return result


@mcp.tool()
async def check_aedt_connection(
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run a real PyAEDT health probe against one explicit PID or gRPC port."""
    return await _worker_call("ping", pid=pid, port=port, timeout=timeout)


@mcp.tool()
async def release_connection(
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Release the broker for one explicit AEDT target without closing AEDT."""
    target = _target(pid, port)
    _stop_solve_monitor(target)
    try:
        result = await worker_client.release_async(target, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - audited then re-raised
        _audit_worker_call("release_connection", pid=pid, port=port, arguments={},
                           outcome="refused", detail="%s: %s" % (type(exc).__name__, exc))
        raise
    _audit_worker_call("release_connection", pid=pid, port=port, arguments={},
                       outcome="allowed")
    return result


@mcp.tool()
async def get_pyaedt_logs(
    tail_lines: int = 200,
    contains: str | None = None,
    max_chars: int = 40000,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return PyAEDT file logs and native AEDT messages for one target."""
    return await _worker_call(
        "get_pyaedt_logs",
        pid=pid,
        port=port,
        arguments={
            "tail_lines": tail_lines,
            "contains": contains,
            "max_chars": max_chars,
        },
        timeout=timeout,
    )


@mcp.tool()
async def run_python_script(
    script_path: str,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Execute a Python script through the selected AEDT Desktop session."""
    if not _arbitrary_code_allowed():
        return _refuse_arbitrary_code("run_python_script", pid=pid, port=port)
    return await _worker_call(
        "run_python_script",
        pid=pid,
        port=port,
        arguments={"script_path": script_path},
        timeout=timeout,
    )


@mcp.tool()
async def request_builder_approval(
    builder_id: str,
    candidate_path: str,
    reason: str,
    request_type: str = "builder_change",
    change_summary: list[str] | None = None,
    new_params: list[dict[str, Any]] | None = None,
    new_enum_values: dict[str, list[Any]] | None = None,
    tested: list[str] | None = None,
    risk_notes: str = "",
    platform: str = "",
    session_id: str = "",
    session_title: str = "",
    output_roots: list[str] | None = None,
    targets: list[dict[str, Any]] | None = None,
    entrypoint: str = "run",
    submit_custom_builder: bool = False,
) -> dict[str, Any]:
    r"""Create an operator approval request for a builder candidate.

    For exports use export_saved_results or export_saved_fields directly.
    Export-only candidates may return use_export_tool without entering the queue.
    For custom behavior outside these tools, submit_custom_builder=True submits the
    original code for normal review. It grants no permissions.

    Call this when ``run_approved_builder`` says the script hash or parameter
    schema is not approved.  You do not need to write the request JSON yourself:
    this tool computes the candidate SHA-256, reads the old approved hash from
    the allowlist, writes the request for the approver GUI, and returns the
    request id/path. It never approves anything and never edits the allowlist.

    Minimal call::

        request_builder_approval(
            builder_id="p0_model",
            candidate_path=r"C:\...\scripts\candidates\p0_model_codex_20261122.py",
            reason="fix half-model port integration line and boundaries",
        )

    First registration of a new builder uses ``request_type="new_builder"`` plus
    absolute ``output_roots`` and at least the complete ``new_params`` schema.
    The operator approves the capability and the GUI creates the allowlist entry;
    the tool itself never edits the allowlist.
    """
    from aedt_guard.approval_contract import (
        ApprovalPreflightError,
        ApprovalRequestError,
        build_request,
    )

    audit_args = {
        "builder_id": builder_id,
        "candidate_path": candidate_path,
        "request_type": request_type,
    }
    if request_type == "new_builder" and entrypoint == "run" and not submit_custom_builder:
        from aedt_guard.export_routing import suggest_export_tool

        route = suggest_export_tool(candidate_path)
        if route:
            _audit_worker_call("request_builder_approval", pid=None, port=None, arguments=audit_args,
                               outcome="redirected", detail=route["next_tool"])
            return {
                **route, "status": "use_export_tool", "approval_required": False,
                "submitted": False, "executed": False, "builder_approved": False,
                "next_step": "Call the named export tool with data only. Do not execute this script.",
            }
    try:
        record, path = build_request(
            builder_id,
            candidate_path,
            reason,
            request_type=request_type,
            change_summary=change_summary,
            new_params=new_params,
            new_enum_values=new_enum_values,
            platform=platform,
            session_id=session_id,
            session_title=session_title,
            tested=tested,
            risk_notes=risk_notes,
            output_roots=output_roots,
            targets=targets,
            entrypoint=entrypoint,
        )
    except ApprovalPreflightError as exc:
        _audit_worker_call(
            "request_builder_approval",
            pid=None,
            port=None,
            arguments=audit_args,
            outcome="refused",
            detail="preflight failed: %s" % str(exc)[:500],
        )
        return {
            "refused": True,
            "status": "preflight_failed",
            "reason": str(exc),
            "preflight": getattr(exc, "preflight", {}),
            "next_step": "fix_candidate_or_declare_missing_schema_and_retry",
        }
    except (ApprovalRequestError, ValueError, OSError) as exc:
        _audit_worker_call(
            "request_builder_approval",
            pid=None,
            port=None,
            arguments=audit_args,
            outcome="refused",
            detail=str(exc)[:500],
        )
        return {"refused": True, "status": "invalid_request", "reason": str(exc)}
    _audit_worker_call(
        "request_builder_approval",
        pid=None,
        port=None,
        arguments=audit_args,
        outcome="allowed",
        detail="request_id=%s" % record["request_id"],
    )
    approved_already = record.get("status") == "approved"
    return {
        "refused": False,
        "status": record["status"],
        "request_id": record["request_id"],
        "request_path": str(path),
        "builder_id": record["builder_id"],
        "request_type": record["request_type"],
        "candidate": record["candidate"],
        "candidate_sha256": record["candidate_sha256"],
        "old_approved_sha256": record["old_approved_sha256"],
        "already_approved": bool(record.get("already_approved")),
        "preflight": record.get("preflight") or {},
        "superseded_requests": list(record.get("superseded_requests") or []),
        "next_step": "retry_run_approved_builder" if approved_already else "wait_for_operator_approval",
        "operator_action": "" if approved_already else "open AEDT Builder Approver",
        "request": record,
    }


@mcp.tool()
async def wait_for_builder_approval(
    request_id: str,
    timeout_s: float = 1800.0,
    poll_interval_s: float = 5.0,
) -> dict[str, Any]:
    """Wait for one approval request once instead of polling in a loop.

    Returns as soon as the request is approved/denied/superseded, or at the
    timeout. On timeout, park the task and continue independent work; do not
    call this repeatedly in a tight loop. Check ``next_step`` for the action.
    """
    from aedt_guard.approval_contract import get_request, reconcile_requests

    if not isinstance(request_id, str) or not request_id.strip():
        raise ValueError("request_id is required")
    timeout = max(1.0, float(timeout_s))
    poll = max(1.0, float(poll_interval_s))
    deadline = time.monotonic() + timeout
    while True:
        reconcile_requests()
        found = get_request(request_id.strip())
        if found is None:
            return {
                "request_id": request_id,
                "status": "missing",
                "terminal": True,
                "next_step": "request_builder_approval",
            }
        data, _path = found
        status = str(data.get("status") or "")
        if status != "pending":
            return {
                "request_id": request_id,
                "status": status,
                "terminal": True,
                "request": data,
                "next_step": (
                    "retry_run_approved_builder"
                    if status == "approved"
                    else "request_builder_approval"
                ),
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "request_id": request_id,
                "status": "pending",
                "terminal": False,
                "timed_out": True,
                "request": data,
                "next_step": "park_task_and_wait_for_operator",
            }
        await asyncio.sleep(min(poll, remaining))


@mcp.tool()
async def run_approved_builder(
    builder_id: str,
    project_path: str,
    outdir: str,
    params: dict[str, Any] | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
    keep_work: bool = False,
    *,
    campaign_id: str | None = None,
    campaign_dir: str | None = None,
    candidate_id: str | None = None,
    purpose: str = "manual",
    source: str = "manual",
    optimizer: str = "",
) -> dict[str, Any]:
    """Run one operator-approved builder entrypoint with typed parameters.

    The builder allowlist (path + SHA-256 + parameter schema + output roots) is an operator-side
    integrity control, not an OS sandbox. The executed code is assembled/verified by the guard from
    the approved entry; the agent supplies only validated primitive parameters. This is the
    autonomous path for repeated modelling runs: no per-run arbitrary-code opt-in is needed.

    Omit PID/port to launch a managed session. An existing window must be empty or contain
    only projects inside this run's working/output directories. If preflight returns
    ``BUILDER_PROJECT_PREFLIGHT``, no script ran. Keep the user's window open and retry
    on an empty desktop. The builder receives a uniquely named copy under ``outdir/_work/<uuid>/``.

    Optional provenance (``campaign_id``, ``campaign_dir``, ``candidate_id``, ``purpose``,
    ``source``, ``optimizer``) is recorded for the approver GUI and is never passed to the
    builder. Defaults are ``purpose=manual`` / ``source=manual``; the aster adapter sets
    ``source=aster`` and a campaign id. This is visibility, not a security boundary.
    """
    import shutil
    import tempfile
    import time
    import uuid

    from aedt_guard.builders import (
        BuilderError,
        get_builder,
        load_allowlist,
        sha256_file,
        target_digest,
        validate_output_dir,
        validate_params,
        validate_project,
    )
    from aedt_guard.physics_gate import (
        PhysicsGateError,
        check_for_run,
        find_contract,
        requirement as physics_requirement,
    )

    audit_args = {"builder_id": builder_id, "params": params or {}, "outdir": outdir}
    from aedt_guard.provenance import record_run

    def _record_provenance(status: str, *, run_id: str = "", error: str = "",
                           artifacts: list[str] | None = None, script_sha: str = "") -> dict[str, Any]:
        return record_run(
            builder_id=builder_id,
            status=status,
            project=project_path,
            outdir=outdir,
            script_sha256=script_sha,
            campaign_id=campaign_id or "",
            campaign_dir=campaign_dir or "",
            candidate_id=candidate_id or "",
            purpose=purpose or "manual",
            source=source or "manual",
            optimizer=optimizer or "",
            run_id=run_id,
            error=error,
            artifacts=artifacts,
            extra={"requested_project": project_path},
        )

    request = {"builder_id": builder_id, "project_path": project_path, "params": params or {},
               "outdir": outdir, "pid": pid, "port": port}
    project_digest = None
    physics_contract = None
    physics_meta: dict[str, Any] = {"required": False, "reason": "not checked"}
    try:
        allowlist = load_allowlist()
        entry = get_builder(allowlist, builder_id)
        request["script_sha256"] = entry["sha256"]
        final_outdir = validate_output_dir(entry, outdir)
        final_project = validate_project(project_path)
        for candidate, label in ((final_project, "project_path"), (final_outdir, "outdir")):
            _reject_guard_state_path(candidate, label)
        project_digest = target_digest(entry, final_project, (params or {}).get("design"))
        source_project_sha256 = sha256_file(final_project)
        request.update(project_path=final_project, outdir=final_outdir, project_sha256=project_digest)
        cleaned = validate_params(entry, params)
        physics_contract, physics_meta = check_for_run(
            final_outdir,
            builder_id=builder_id,
            design=cleaned.get("design") if isinstance(cleaned.get("design"), str) else None,
            project_sha256=project_digest,
        )
        request["physics_contract"] = physics_meta
    except PhysicsGateError as exc:
        reason = str(exc)
        contract_present = find_contract(final_outdir) is not None
        gate_status = "physics_contract_invalid" if contract_present else "physics_contract_required"
        gate_code = "PHYSICS_CONTRACT_INVALID" if contract_present else "PHYSICS_CONTRACT_REQUIRED"
        physics_meta = {
            "required": physics_requirement(builder_id)[0],
            "reason": reason,
            "contract_present": contract_present,
        }
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="refused",
            detail=("physics contract gate refused: %s" % exc)[:500],
        )
        _record_provenance("refused", error=reason)
        return {
            "refused": True,
            "executed": False,
            "builder_id": builder_id,
            "status": gate_status,
            "reason_code": gate_code,
            "reason": reason,
            "physics_contract": physics_meta,
            "next_step": (
                "Create or repair <outdir>/physics_contract.json (or "
                "<outdir>/../physics_contract.json) with schema_version, case_id, "
                "band_ghz, mechanisms, predictions, invariants, and "
                "falsification_tests before retrying the builder."
            ),
            "provenance": _record_provenance("refused", error=reason),
        }
    except (BuilderError, ValueError, OSError) as exc:
        reason = str(exc)
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="refused",
            detail=("allowlist/params/path refused: %s" % exc)[:500],
        )
        response: dict[str, Any] = {
            "refused": True,
            "executed": False,
            "builder_id": builder_id,
            "reason": reason,
            "provenance": _record_provenance("refused", error=reason),
        }
        if "hash changed" in reason or "hash" in reason.lower() and "approved" in reason.lower():
            response.update(
                {
                    "status": "approval_required",
                    "approval_required": True,
                    "reason_code": "BUILDER_HASH_MISMATCH",
                    "next_tool": "request_builder_approval",
                    "request_template": {
                        "builder_id": builder_id,
                        "candidate_path": "<absolute path of the modified candidate .py>",
                        "reason": "<why the builder must change>",
                    },
                }
            )
        elif any(fragment in reason for fragment in (
            "not allowed", "missing required", "must be one of", "below minimum", "above maximum"
        )):
            response.update(
                {
                    "status": "approval_required",
                    "approval_required": True,
                    "reason_code": "PARAM_SCHEMA_MISMATCH",
                    "next_tool": "request_builder_approval",
                    "request_template": {
                        "builder_id": builder_id,
                        "candidate_path": "<approved script path, or a modified candidate>",
                        "request_type": "schema_only",
                        "reason": "<which parameter/values the operator must allow>",
                    },
                }
            )
        if response.get("approval_required"):
            response["request"] = request
        return response

    # Admission follows approval, before touching an AEDT window or creating a
    # working copy. A queue refusal must never look like a worker timeout.
    if pid is not None or port is not None:
        _target(pid, port)
    try:
        lease = await acquire_async(
            f"builder:{builder_id}", pid=pid, port=port,
            key="out:" + str(Path(final_outdir).resolve()).casefold(),
            cores=_requested_cores(cleaned),
            timeout_s=300.0 if timeout is None else max(0.0, min(300.0, timeout)),
        )
    except ResourceBusy as exc:
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="refused", detail=str(exc),
        )
        return {
            "builder_id": builder_id, "refused": True, "executed": False,
            "status": "resource_busy", "reason_code": "RESOURCE_BUSY", "reason": str(exc),
            "provenance": _record_provenance("refused", error=str(exc)),
        }
    started = time.time()
    uncertain = False
    submitted = False
    execution_id = f"builder-{uuid.uuid4().hex}"
    work_root = Path(final_outdir) / "_work"
    work_dir = None
    working_project = None
    retain_work = bool(keep_work)
    launched: dict[str, Any] | None = None
    launched_pid: int | None = None
    try:
        work_root.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="w", dir=work_root))
        # Unique stem: PyAEDT matches an already-open project by file stem, so a copy that keeps
        # the original name could silently attach to and mutate the original project.
        working_name = "p0work_%s%s" % (uuid.uuid4().hex, Path(final_project).suffix)
        working_project = work_dir / working_name
        shutil.copy2(final_project, working_project)
        if sha256_file(working_project) != source_project_sha256:
            raise BuilderError("source project changed during preparation")
        if pid is None and port is None:
            launched = await launch_aedt(non_graphical=True)
            lease.bind(int(launched["pid"]), launched.get("port"))
            launched_pid = int(launched["pid"])
            pid = launched_pid
            port = None

        detail = json.dumps(
            {"builder_id": builder_id, "script_sha256": entry["sha256"],
             "params": cleaned, "outdir": final_outdir},
            ensure_ascii=False, sort_keys=True,
        )[:500]
        await asyncio.to_thread(lease.begin_solve)
        submitted = True
        result = await _worker_call(
            "run_approved_builder",
            pid=pid,
            port=port,
            arguments={
                "builder_id": builder_id,
                "params": cleaned,
                "project_path": str(working_project),
                "outdir": final_outdir,
            },
            timeout=timeout if timeout is not None else 1800.0,
            detail=detail,
        )
        result["builder"] = builder_id
        result["params"] = cleaned
        if result.get("run_id"):
            result["worker_run_id"] = str(result["run_id"])
        result["run_id"] = execution_id
        if result.get("script_sha256") != entry["sha256"]:
            raise BuilderError("approved Builder identity changed during execution")
        result["project_sha256"] = source_project_sha256
        result["physics_contract"] = physics_meta
        result["requested_project"] = final_project
        result["working_project"] = str(working_project)
        result["work_retained"] = bool(retain_work)
        result["work_dir"] = str(work_dir) if retain_work else None
        if launched is not None:
            result["launched_session"] = {
                "pid": launched.get("pid"),
                "port": launched.get("port"),
                "managed": launched.get("managed"),
            }
        saved = None
        inner = result.get("result")
        if isinstance(inner, dict):
            saved = inner.get("saved")
        if isinstance(saved, str) and saved.lower().endswith(".aedt"):
            saved_path = Path(saved)
            if not saved_path.is_file():
                result["artifact_warning"] = "builder reported a saved artifact that does not exist"
        artifacts = []
        for path in Path(final_outdir).rglob("*"):
            try:
                if path == work_dir or work_dir in path.parents:
                    continue
                if path.is_file() and path.stat().st_mtime >= started - 2:
                    artifacts.append(str(path))
            except OSError:
                continue
        result["artifacts"] = artifacts[:100]
        # The working copy is removed on success (the source project must stay
        # untouched), but the solver profile is small and is the only record of
        # adaptive convergence / memory. Keep a copy outside _work so a run's
        # cost evidence survives the cleanup.
        preserved_profiles: list[str] = []
        try:
            profile_dir = Path(final_outdir) / "_profiles"
            for profile in Path(work_dir).rglob("*.profile"):
                if not profile.is_file():
                    continue
                relative = profile.relative_to(Path(work_dir))
                target_profile = profile_dir / relative
                target_profile.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(profile, target_profile)
                preserved_profiles.append(str(target_profile))
        except OSError:
            preserved_profiles = []
        result["preserved_profiles"] = preserved_profiles
        if not artifacts:
            result["artifact_warning"] = "no new artifact appeared under outdir during the run"
        result["provenance"] = _record_provenance(
            "completed",
            run_id=result["run_id"],
            artifacts=result["artifacts"],
            script_sha=str(entry.get("sha256") or ""),
        )
        return result
    except asyncio.CancelledError:
        # The client/tool cancellation does not prove the worker stopped; keep the working copy.
        if submitted:
            retain_work = uncertain = True
        _record_provenance("cancelled", run_id=execution_id,
                           error="client cancelled while worker was running")
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="refused",
            detail="builder cancelled by client; working copy retained for the running worker",
        )
        raise
    except (TimeoutError, WorkerTimeoutError) as exc:
        # A client/tool timeout is not proof that the solver stopped.  Closing the
        # desktop here aborted long builds that were still running and forced the
        # caller to launch a fresh session on retry.  Keep both the working copy
        # and the managed session so the caller can inspect artifacts or poll it.
        if not submitted:
            raise
        retain_work = uncertain = True
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="timeout",
            detail=("builder call timed out; worker/session retained: %s: %s"
                    % (type(exc).__name__, exc))[:500],
        )
        artifacts = []
        try:
            for path in Path(final_outdir).rglob("*"):
                if path == work_dir or (work_dir is not None and work_dir in path.parents):
                    continue
                if path.is_file() and path.stat().st_mtime >= started - 2:
                    artifacts.append(str(path))
        except OSError:
            pass
        return {
            "builder_id": builder_id,
            "run_id": execution_id,
            "executed": False,
            "status": "timeout",
            "timed_out": True,
            "session_retained": True,
            "work_retained": True,
            "pid": pid,
            "port": port,
            "outdir": final_outdir,
            "working_project": str(working_project) if working_project else None,
            "artifacts": artifacts[:100],
            "message": (
                "The builder call exceeded its client timeout. The worker/AEDT "
                "session was kept alive; do not launch another session. Wait for "
                "the pending request to settle, then inspect artifacts or query "
                "get_analysis_status with this pid/port."
            ),
            "provenance": _record_provenance("timeout", run_id=execution_id, error=str(exc)),
        }
    except Exception as exc:  # noqa: BLE001 - report + cleanup
        if isinstance(exc, (WorkerProcessError, WorkerProtocolOutputError)):
            retain_work = uncertain = True
        preflight = isinstance(exc, WorkerRemoteError) and exc.code == "builder_project_preflight"
        provenance = _record_provenance("refused" if preflight else "failed", run_id=execution_id,
                                        error="%s: %s" % (type(exc).__name__, exc))
        _audit_worker_call(
            "run_approved_builder", pid=pid, port=port,
            arguments=audit_args, outcome="refused",
            detail=("builder execution failed: %s: %s" % (type(exc).__name__, exc))[:500],
        )
        if launched_pid is not None and not uncertain:
            try:
                await asyncio.wait_for(
                    disconnect_from_aedt(pid=launched_pid, close_desktop=True),
                    timeout=15.0,
                )
            except Exception:  # noqa: BLE001 - cleanup best effort; do not block the tool
                pass
        if isinstance(exc, ResourceBusy) and not submitted:
            return {"builder_id": builder_id, "refused": True, "executed": False,
                    "status": "resource_busy", "reason_code": "RESOURCE_BUSY", "reason": str(exc),
                    "provenance": provenance}
        if preflight:
            return {
                "builder_id": builder_id, "run_id": execution_id, "executed": False, "refused": True,
                "status": "preflight_refused", "reason_code": "BUILDER_PROJECT_PREFLIGHT",
                "reason": exc.message, "provenance": provenance,
            }
        raise
    finally:
        if not retain_work and work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
            try:
                work_root.rmdir()
            except OSError:
                pass
        lease.release(uncertain=uncertain)


@mcp.tool()
async def run_python_code(
    code: str,
    pid: int | None = None,
    port: int | None = None,
    run_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Execute inline Python in the persistent PyAEDT broker namespace."""
    if not _arbitrary_code_allowed():
        return _refuse_arbitrary_code("run_python_code", pid=pid, port=port)
    return await _worker_call(
        "run_python_code",
        pid=pid,
        port=port,
        arguments={"code": code, **({"run_token": run_token} if run_token else {})},
        timeout=timeout,
    )


@mcp.tool()
async def list_projects(
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """List all open projects in one explicit AEDT target."""
    return await _worker_call("list_projects", pid=pid, port=port, timeout=timeout)


@mcp.tool()
async def list_designs(
    project_name: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """List designs in one project or across all open projects."""
    return await _worker_call(
        "list_designs",
        pid=pid,
        port=port,
        arguments={"project_name": project_name},
        timeout=timeout,
    )


@mcp.tool()
async def open_project(
    project_path: str,
    design_name: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Open an AEDT project and optionally activate a named design."""
    return await _worker_call(
        "open_project",
        pid=pid,
        port=port,
        arguments={
            "project_path": project_path,
            "design_name": design_name,
        },
        timeout=timeout,
    )


@mcp.tool()
async def create_design(
    app_type: AEDTAppType,
    design_name: str | None = None,
    project_name: str | None = None,
    solution_type: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Create HFSS, Maxwell, Icepak, Q2D/Q3D, Circuit, or another AEDT design."""
    return await _worker_call(
        "create_design",
        pid=pid,
        port=port,
        arguments={
            "app_type": app_type,
            "design_name": design_name,
            "project_name": project_name,
            "solution_type": solution_type,
        },
        timeout=timeout,
    )


@mcp.tool()
async def get_project_info(
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return project and active design metadata for one explicit AEDT target."""
    return await _worker_call("project_info", pid=pid, port=port, timeout=timeout)


@mcp.tool()
async def close_projects(
    project_names: list[str],
    save: bool = False,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
    expected_project_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Close named projects. For automatic cleanup require exact absolute paths by name."""
    return await _worker_call(
        "close_projects",
        pid=pid,
        port=port,
        arguments={"project_names": project_names, "save": save, **(
            {"expected_project_paths": expected_project_paths} if expected_project_paths is not None else {}
        )},
        timeout=timeout,
    )


@mcp.tool()
async def create_hfss_design(
    project_name: str,
    design_name: str,
    solution_type: str = "DrivenModal",
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Create or activate a named HFSS design in one explicit AEDT target."""
    return await _worker_call(
        "create_hfss_design",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "solution_type": solution_type,
        },
        timeout=timeout,
    )


@mcp.tool()
async def save_project(
    project_name: str | None = None,
    save_as: str | None = None,
    path: str = "",
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Save a named or active project, optionally to a new path."""
    _reject_guard_state_path(path or save_as, "save_project output")
    return await _worker_call(
        "save_project",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "save_as": save_as,
            "path": path,
        },
        timeout=timeout,
    )


@mcp.tool()
async def validate_design(
    project_name: str | None = None,
    design_name: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Validate an AEDT design without starting a solve."""
    return await _worker_call(
        "validate_design",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
        },
        timeout=timeout,
    )


def _requested_cores(arguments: dict[str, Any]) -> int | None:
    cores = arguments.get("num_cores")
    tasks = arguments.get("num_tasks")
    # The Builder's numeric schema normalises integers to floats.
    def positive(value: Any) -> bool:
        return (type(value) is int or type(value) is float and value.is_integer()) and value > 0

    if not positive(cores):
        return None
    return int(cores) * (int(tasks) if positive(tasks) else 1)


# Keep a strong reference until completion. A broker release during submission
# removes its marker so a delayed response cannot cause an automatic reconnect.
_solve_monitors: dict[AedtTarget, Lease | asyncio.Task] = {}
_SOLVE_POLL_S = 5.0
_SOLVE_SETTLE_S = 20.0


def _forget_monitor(monitor: Lease | asyncio.Task) -> None:
    for target, active in list(_solve_monitors.items()):
        if active is monitor:
            del _solve_monitors[target]


def _stop_solve_monitor(target: AedtTarget) -> None:
    monitor = _solve_monitors.get(target)
    if monitor is not None:
        _forget_monitor(monitor)
    if isinstance(monitor, asyncio.Task):
        monitor.cancel()


async def _solve_call(
    command: str, *, pid: int | None, port: int | None, arguments: dict[str, Any],
    timeout: float | None, poll: bool = False, blocking_timeout_s: float | None = None,
    blocking_poll_interval_s: float = 5.0,
) -> dict[str, Any]:
    """Reserve before submitting. Only a definite refusal or solver exit frees capacity."""
    target = _target(pid, port)
    wr90 = command == "build_wr90_waveguide"
    try:
        lease = await acquire_async(
            command, pid=pid, port=port, timeout_s=0,
            cores=2 if wr90 else _requested_cores(arguments),
        )
    except ResourceBusy as exc:
        _audit_worker_call(command, pid=pid, port=port, arguments=arguments,
                           outcome="refused", detail=str(exc))
        raise
    uncertain = False
    handed_off = False
    try:
        # An operator may release the broker using either alias of this session.
        targets = {target} | {AedtTarget(kind, lease.target[kind])
                              for kind in ("pid", "port") if lease.target.get(kind)}
        _solve_monitors.update(dict.fromkeys(targets, lease))
        if lease.enabled and not (wr90 or arguments.get("acf_file") or arguments.get("analyze_all_designs")):
            tasks = arguments.get("num_tasks") or 1
            if tasks < 1 or tasks > lease.cores:
                raise ValueError("num_tasks must fit within the reserved core count")
            if arguments.get("num_cores") is None:
                arguments["num_cores"] = lease.cores // tasks
            arguments["use_auto_settings"] = False
        single = (not wr90 and not mcp.operator_debug and not arguments.get("solve_in_batch")
                  and not arguments.get("analyze_all_designs") and not arguments.get("run_in_thread")
                  and arguments.get("machine", "localhost") == "localhost")
        ticket = await asyncio.to_thread(
            lease.begin_solve, arguments.get("project_name"), arguments.get("design_name"),
            arguments.get("setup_name") if single else None,
        )
        if ticket:
            arguments = dict(arguments, _resource_ticket=ticket)
        result = await _worker_call(
            command, pid=pid, port=port, arguments=arguments, timeout=timeout,
        )
        if (wr90 or arguments.get("blocking") or result.get("native_blocking") is True
                or result.get("started") is False or result.get("api_returned_success") is False
                or result.get("solver_completion_confirmed") is True):
            if ticket and lease.finish_solve():
                result.update(blocking_status="interrupted", reason_code="MEMORY_PROTECTION_STOP",
                              solver_completion_confirmed=False, convergence_confirmed=False)
            return result
        if _solve_monitors.get(target) is not lease:
            uncertain = True  # Client detached while the solve was being submitted.
            return result

        def finish(task: asyncio.Task) -> None:
            _forget_monitor(task)
            # A task can be cancelled even before the first poll begins.
            idle = (not task.cancelled() and task.exception() is None
                    and task.result()["blocking_status"] in ("completed", "interrupted"))
            lease.release(uncertain=not idle)

        async def track():
            state = await _poll_submitted_solve(
                pid=pid, port=port, arguments=arguments, timeout=timeout, background=not poll,
                blocking_timeout_s=blocking_timeout_s, blocking_poll_interval_s=blocking_poll_interval_s,
            )
            if state["blocking_status"] == "completed" and ticket and lease.finish_solve():
                state.update(blocking_status="interrupted", reason_code="MEMORY_PROTECTION_STOP")
            return state

        monitor = asyncio.create_task(track())
        _solve_monitors.update(dict.fromkeys(targets, monitor))
        monitor.add_done_callback(finish)
        handed_off = True
        if poll:
            result.update(await monitor)
        return result
    except WorkerRemoteError as exc:
        if exc.message.startswith("RESOURCE_BUSY:"):
            raise ResourceBusy(exc.message) from exc
        raise
    except (asyncio.CancelledError, TimeoutError, WorkerTimeoutError,
            WorkerProcessError, WorkerProtocolOutputError):
        uncertain = True
        raise
    finally:
        if not handed_off:
            _forget_monitor(lease)
            lease.release(uncertain=uncertain)


@mcp.tool()
async def analyze_design(
    setup_name: str | None = None,
    project_name: str | None = None,
    design_name: str | None = None,
    num_cores: int | None = None,
    num_tasks: int | None = None,
    num_gpus: int | None = None,
    acf_file: str | None = None,
    use_auto_settings: bool = True,
    solve_in_batch: bool = False,
    machine: str = "localhost",
    run_in_thread: bool = False,
    revert_to_initial_mesh: bool = False,
    analyze_all_designs: bool = False,
    icepak_safe_mode: bool = True,
    save_before_solve: bool = False,
    blocking: bool = False,
    blocking_timeout_s: float | None = None,
    blocking_poll_interval_s: float = 5.0,
    pid: int | None = None,
    port: int | None = None,
    run_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Validate and submit an analysis; Icepak uses safe single-core defaults.

    ``save_before_solve`` defaults to ``False`` to avoid an implicit project
    write. HFSS returns a native solver/frequency snapshot where supported;
    if an explicit save changes a known setting, submission is refused. This
    check does not guarantee settings after batch mode's internal save.
    API success is submission evidence, not completion or convergence proof.

    ``blocking=true`` (v1.5, additive) makes this tool poll analysis_status
    after the submission until the solver reports idle, the timeout expires,
    or polling errors. It requires ``project_name`` and ``design_name``.
    Solver idle is still not convergence proof: run ``finalize_solve`` and
    verify the evidence before reporting results. With ``blocking=false``
    (default) the return value is exactly the pre-v1.5 payload.
    """
    if blocking and (not project_name or not design_name):
        raise ValueError("blocking=true requires project_name and design_name")
    return await _solve_call(
        "analyze_design",
        pid=pid,
        port=port,
        poll=blocking,
        blocking_timeout_s=blocking_timeout_s,
        blocking_poll_interval_s=blocking_poll_interval_s,
        arguments={
            "setup_name": setup_name,
            "project_name": project_name,
            "design_name": design_name,
            "num_cores": num_cores,
            "num_tasks": num_tasks,
            "num_gpus": num_gpus,
            "acf_file": acf_file,
            "use_auto_settings": use_auto_settings,
            "solve_in_batch": solve_in_batch,
            "machine": machine,
            "run_in_thread": run_in_thread,
            "revert_to_initial_mesh": revert_to_initial_mesh,
            "analyze_all_designs": analyze_all_designs,
            "icepak_safe_mode": icepak_safe_mode,
            "save_before_solve": save_before_solve,
            **({"run_token": run_token} if run_token else {}),
        },
        timeout=timeout if timeout is not None else 600.0,
    )


async def _poll_submitted_solve(
    *, pid: int | None, port: int | None, arguments: dict[str, Any], timeout: float | None,
    background: bool, blocking_timeout_s: float | None, blocking_poll_interval_s: float,
) -> dict[str, Any]:
    started_at = time.monotonic()
    interval = _SOLVE_POLL_S if background else max(1.0, float(blocking_poll_interval_s))
    # Non-HFSS and unnamed designs must never be opened by a background poll.
    status_args = {"desktop_only": True} if background else {
        "project_name": arguments["project_name"], "design_name": arguments["design_name"],
        "setup_name": arguments.get("setup_name") or "",
    }
    saw_running = False
    polls = 0
    blocking_status = "error"
    last_status: dict[str, Any] = {}
    while True:
        if background or polls:
            await asyncio.sleep(interval)
        polls += 1
        try:
            last_status = await _worker_call(
                "analysis_status",
                pid=pid,
                port=port,
                arguments=status_args,
                timeout=30.0 if background else timeout,
            )
            running = last_status.get("running")
            if type(running) is not bool:
                raise ValueError("AEDT did not report a definite simulation state")
        except Exception as exc:  # noqa: BLE001
            blocking_status = "error"
            last_status = {"poll_error": repr(exc)[:300]}
            break
        elapsed = time.monotonic() - started_at
        saw_running |= running
        # AEDT can report idle briefly before the submitted solver starts.
        if not running and (saw_running or elapsed >= _SOLVE_SETTLE_S):
            blocking_status = "completed"
            break
        if blocking_timeout_s is not None and elapsed >= float(blocking_timeout_s):
            blocking_status = "timed_out"
            break
    return {
        "blocking_requested": True,
        "blocking_status": blocking_status,
        "blocking_elapsed_s": round(time.monotonic() - started_at, 2),
        "blocking_timeout_s": blocking_timeout_s,
        "blocking_poll_interval_s": interval,
        "blocking_poll_count": polls,
        "blocking_last_status": last_status,
        "blocking_note": "blocking_status 'completed' means the solver reported idle, "
                        "not that convergence or result integrity were verified; "
                        "call finalize_solve and verify the evidence.",
    }


@mcp.tool()
async def export_results(
    output_path: str,
    export_type: str = "touchstone",
    setup_name: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
    project_name: str | None = None,
    design_name: str | None = None,
    sweep_name: str | None = None,
) -> dict[str, Any]:
    """Export touchstone, profile, convergence or mesh without Builder approval.

    Select project_name and design_name for an open design. For Touchstone,
    specify setup_name and sweep_name to select a particular saved sweep.
    """
    _reject_guard_state_path(output_path, "export_results output")
    return await _worker_call(
        "export_results",
        pid=pid,
        port=port,
        arguments={
            "output_path": output_path,
            "export_type": export_type,
            "setup_name": setup_name,
            "sweep_name": sweep_name,
            "project_name": project_name,
            "design_name": design_name,
        },
        timeout=timeout if timeout is not None else 600.0,
    )


@mcp.tool()
async def screenshot(
    path: str = "screenshot.jpg",
    project: str | None = None,
    design: str | None = None,
    plot_type: str = "model",
    resolution: Literal["1080p", "4k"] = "1080p",
    open_viewer: bool = True,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
    plot_name: str | None = None,
) -> list[TextContent | ImageContent]:
    """Capture an AEDT model or a named HFSS field/mesh plot, without Builder approval."""
    _reject_guard_state_path(path, "screenshot output")
    result = await _worker_call(
        "screenshot",
        pid=pid,
        port=port,
        arguments={
            "path": path,
            "project": project,
            "design": design,
            "plot_type": plot_type,
            "plot_name": plot_name,
            "resolution": resolution,
            "open_viewer": open_viewer,
        },
        timeout=timeout,
    )
    encoded = str(result.pop("data_base64"))
    mime_type = str(result.pop("mime_type", "image/jpeg"))
    return [
        TextContent(
            type="text",
            text=json.dumps(result, ensure_ascii=False, indent=2),
        ),
        ImageContent(type="image", data=encoded, mimeType=mime_type),
    ]


@mcp.tool()
async def export_config(
    output: str | None = None,
    project: str | None = None,
    design: str | None = None,
    overwrite: bool = False,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Export an active design configuration as JSON and return it inline."""
    _reject_guard_state_path(output, "export_config output")
    return await _worker_call(
        "export_config",
        pid=pid,
        port=port,
        arguments={
            "output": output,
            "project": project,
            "design": design,
            "overwrite": overwrite,
        },
        timeout=timeout,
    )


@mcp.tool()
async def clear_aedt(
    close_projects: bool = True,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Clear AEDT messages and optionally close all open projects."""
    return await _worker_call(
        "clear_aedt",
        pid=pid,
        port=port,
        arguments={"close_projects": close_projects},
        timeout=timeout,
    )


@mcp.tool()
async def get_model_info(
    design_name: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return active model, design type, and project path metadata."""
    return await _worker_call(
        "get_model_info",
        pid=pid,
        port=port,
        arguments={"design_name": design_name},
        timeout=timeout,
    )


@mcp.tool()
def get_guidelines_for(content: GuidelinesContent) -> str:
    """Return solver and workflow guidance, including an Icepak checklist."""
    return get_guidelines(content)


@mcp.tool()
async def start_analysis(
    project_name: str,
    design_name: str,
    setup_name: str,
    pid: int | None = None,
    port: int | None = None,
    blocking: bool = False,
    run_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Start a named HFSS analysis; non-blocking is the default."""
    return await _solve_call(
        "start_analysis",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "setup_name": setup_name,
            "blocking": blocking,
            **({"run_token": run_token} if run_token else {}),
        },
        timeout=timeout,
    )


@mcp.tool()
async def get_analysis_status(
    project_name: str,
    design_name: str,
    setup_name: str = "",
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return running state and setup metadata; idle/old results do not prove a new solve completed."""
    return await _worker_call(
        "analysis_status",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "setup_name": setup_name,
        },
        timeout=timeout,
    )


@mcp.tool()
async def build_wr90_waveguide(
    pid: int | None = None,
    port: int | None = None,
    project_name: str = "Classic_WR90_Waveguide",
    design_name: str = "WR90_TE10",
    output_dir: str = "",
    solve: bool = True,
    run_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Build, validate, solve, and export a classic WR-90 TE10 HFSS case."""
    destination = output_dir.strip() or str(
        Path(__file__).resolve().parent / "test-artifacts" / "WR90_Waveguide"
    )
    call = _solve_call if solve else _worker_call
    return await call(
        "build_wr90_waveguide",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "solution_type": "DrivenModal",
            "output_dir": destination,
            "solve": solve,
            **({"run_token": run_token} if run_token else {}),
        },
        timeout=timeout if timeout is not None else 1800.0,
    )


register_maxwell_tools(mcp, _worker_call)


# ---------------------------------------------------------------------------
# v1.5 guarded-workflow tools (additive; existing tools unchanged)
# ---------------------------------------------------------------------------

@mcp.tool()
async def abort_analysis(
    project_name: str,
    design_name: str,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Stop simulations for one design on an explicit AEDT target.

    This is a fixed control-plane tool: it calls PyAEDT's ``stop_simulations``
    with a clean stop and performs no geometry, solve-setup or report changes.
    During memory blocks or AI holds, use protect_resources with a fresh
    eligible_stop.ticket. This legacy tool cannot override those protections.
    """
    if (pid is None) == (port is None):
        raise ValueError("abort_analysis needs exactly one explicit AEDT pid or grpc port")
    status = await asyncio.to_thread(resource_status)
    if status["memory_pressure"]["blocked"] or status["ai_hold"]:
        raise ValueError("Memory protection is active. Use protect_resources with the current "
                         "eligible_stop.ticket. Do not fall back to an unrestricted abort.")
    return await _worker_call(
        "abort_analysis",
        pid=pid,
        port=port,
        arguments={"project_name": project_name, "design_name": design_name},
        timeout=timeout if timeout is not None else 300.0,
    )


@mcp.tool()
async def preflight_design(
    project_name: str,
    design_name: str,
    setup_name: str | None = None,
    require_ff_sphere: bool = True,
    validate_attempts: int = 3,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Fail-closed pre-submission checks for one design.

    Repeats geometry validation ``validate_attempts`` times (AEDT validation
    can transiently report false right after edits), checks that an
    infinite-sphere/radiation setup exists when ``require_ff_sphere`` is true
    (far fields are all zero when it is inserted only after solving), and
    probes whether the named setup already has solution data. Any hard failure
    raises instead of returning a passing payload.
    """
    return await _worker_call(
        "preflight_design",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "setup_name": setup_name,
            "require_ff_sphere": require_ff_sphere,
            "validate_attempts": validate_attempts,
        },
        timeout=timeout,
    )


@mcp.tool()
async def finalize_solve(
    project_name: str,
    design_name: str,
    setups: list[str] | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Save the project and verify per-setup solution data presence.

    Saving is mandatory (``save_project`` returning False or raising makes the
    call fail with E_SAVE_MISSING). Then each setup is probed; setups without
    solution data are listed under ``incomplete_setups`` and
    ``solution_data_complete`` stays false, so a run cannot be reported as
    COMPLETED while data is missing. If no setup is known missing but one
    cannot be verified, the aggregate is null and unverified_setups lists it.
    """
    return await _worker_call(
        "finalize_solve",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "setups": setups,
        },
        timeout=timeout if timeout is not None else 600.0,
    )


@mcp.tool()
async def export_saved_results(
    project_path: str,
    design_name: str,
    output_dir: str,
    exports: ExportBatch,
    expected_project_sha256: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Batch-export an existing HFSS project without Builder approval, saving or solving.

    Use an empty managed instance, a closed absolute .aedt path and a new local
    directory under an existing parent. exports is a list of 1–32 data-only requests.
    Examples: {"kind":"variables"}, {"kind":"step","objects":["Patch"]},
    {"kind":"report_data","report_name":"Gain Plot1"},
    {"kind":"solution_data","solution":"Setup1 : Sweep","expressions":["S(1,1)"]},
    {"kind":"farfield","setup_name":"Setup1","sweep_name":"Sweep",
    "cuts":["sphere_grid"],"frequencies_ghz":[14,16]}.
    Other kinds include sat, config, model_image, preview, report_image, field_plot,
    field_image, parametric, touchstone, profile, mesh and convergence.
    Use export_saved_fields for E/H samples at arbitrary points. The tool opens
    only a snapshot, retains it for inspection, and returns exports.json with hashes.
    """
    from aedt_guard.field_snapshot import check_export_paths

    check_export_paths(project_path=project_path, output_dir=output_dir, points_file=None)
    batch = parse_batch(exports)
    return await _worker_call(
        "export_saved_results", pid=pid, port=port,
        arguments={
            "project_path": project_path, "design_name": design_name, "output_dir": output_dir,
            "exports": [item.model_dump(exclude_none=True) for item in batch],
            "expected_project_sha256": expected_project_sha256,
        },
        timeout=timeout if timeout is not None else 1800.0,
    )


@mcp.tool()
async def export_saved_fields(
    project_path: str,
    design_name: str,
    solution: str,
    frequencies_ghz: list[float],
    output_dir: str,
    points_mm: list[list[float]] | None = None,
    points_file: str | None = None,
    fields: list[Literal["E", "H"]] | None = None,
    components: list[Literal["X", "Y", "Z"]] | None = None,
    expected_project_sha256: str | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Export saved complex HFSS near fields without Builder approval or a solve.

    Target an empty managed AEDT instance. Supply an absolute closed .aedt path
    with adjacent .aedtresults, an existing "Setup : Sweep", saved GHz frequencies,
    and a new output directory. Provide either global [x,y,z] points_mm or an
    absolute .pts file with Unit=mm and one XYZ row per point. Default: both E
    and H, all XYZ components, Real and Imag at 0 deg. The tool opens only a
    snapshot, closes it without saving and returns a field-export.json manifest
    for the scalar .fld files. Missing fields are never solved automatically.
    Check saved frequencies separately if frequency_inventory_checked is false.
    """
    from aedt_guard.field_snapshot import check_export_paths

    check_export_paths(project_path=project_path, output_dir=output_dir, points_file=points_file)
    return await _worker_call(
        "export_saved_fields",
        pid=pid,
        port=port,
        arguments={
            "project_path": project_path,
            "design_name": design_name,
            "solution": solution,
            "frequencies_ghz": frequencies_ghz,
            "output_dir": output_dir,
            "points_mm": points_mm,
            "points_file": points_file,
            "fields": fields,
            "components": components,
            "expected_project_sha256": expected_project_sha256,
        },
        timeout=timeout if timeout is not None else 1800.0,
    )


@mcp.tool()
async def export_farfield_report(
    project_name: str,
    design_name: str,
    setup_name: str,
    output_dir: str,
    cuts: list[str] | None = None,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
    sweep_name: str | None = None,
    frequencies_ghz: list[float] | None = None,
    include_directivity: bool = False,
    realized_gain_run_id: str | None = None,
    realized_gain_sphere: str | None = None,
) -> dict[str, Any]:
    """Read saved far-field data from an open design without creating reports.

    Supported cuts: theta_phi0, theta_phi90, phi_theta90, sphere_grid. Set
    frequencies_ghz and sweep_name for multiple saved frequencies. Optional
    realized_gain_sphere selects an existing sphere even for ordinary cuts.
    realized_gain_run_id adds a numeric realized gain grid. Use a fresh output
    directory. Missing saved data fails without a solve. Non-empty rows do
    not by themselves prove the far field belongs to the latest solve.
    """
    _reject_guard_state_path(output_dir, "far-field output")
    spec = FarFieldExport(
        kind="farfield", setup_name=setup_name, sweep_name=sweep_name or "LastAdaptive",
        cuts=cuts or ["theta_phi0", "phi_theta90"], frequencies_ghz=frequencies_ghz,
        include_directivity=include_directivity, realized_gain_run_id=realized_gain_run_id,
        realized_gain_sphere=realized_gain_sphere,
    )
    return await _worker_call(
        "export_farfield_report",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_name,
            "design_name": design_name,
            "output_dir": output_dir,
            "read_solution_data": True,
            **spec.model_dump(exclude={"kind"}, exclude_none=True),
        },
        timeout=timeout if timeout is not None else 600.0,
    )


@mcp.tool()
async def set_infinite_sphere(
    project_path: str,
    design_name: str,
    name: str = "InfiniteSphere",
    theta_start: float = 0.0,
    theta_stop: float = 180.0,
    theta_step: float = 10.0,
    phi_start: float = 0.0,
    phi_stop: float = 360.0,
    phi_step: float = 10.0,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Set only the far-field infinite-sphere sampling ranges.

    This is the fixed, non-code way to obtain a native 360-degree E-plane setup
    (for example ``theta_start=-180, theta_stop=180, theta_step=5``) without
    changing a builder script and without an approval request. It edits only the
    named Radiation/infinite-sphere field setup; geometry, materials, ports,
    excitations and the solve setup are untouched. Existing solved fields are
    reused: far-field sampling is post-processing, so no FEM re-solve is needed;
    only recreate/export the report to read the new angles. The tool never uses
    arbitrary Python code.
    """
    _reject_guard_state_path(project_path, "project path")
    if (pid is None) == (port is None):
        raise ValueError("infinite-sphere setup needs exactly one explicit AEDT pid or grpc port")
    opened = await _worker_call(
        "open_project",
        pid=pid,
        port=port,
        arguments={"project_path": project_path, "design_name": design_name},
        timeout=timeout if timeout is not None else 600.0,
    )
    if not isinstance(opened, dict) or opened.get("opened") is False:
        return {"configured": False, "open_result": opened}
    result = await _worker_call(
        "set_infinite_sphere",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_path,
            "design_name": design_name,
            "name": name,
            "theta_start": theta_start,
            "theta_stop": theta_stop,
            "theta_step": theta_step,
            "phi_start": phi_start,
            "phi_stop": phi_stop,
            "phi_step": phi_step,
        },
        timeout=timeout if timeout is not None else 600.0,
    )
    result["configured"] = bool(result.get("field_setup_created", True))
    return result


@mcp.tool()
async def export_report_image(
    project_path: str,
    design_name: str,
    output_dir: str,
    setup_name: str = "Setup1",
    frequency: str = "10GHz",
    plots: list[str] | None = None,
    report_name: str | None = None,
    report_specs: list[dict[str, Any]] | None = None,
    keep_report: bool = False,
    width: int = 1600,
    height: int = 1200,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Export fixed AEDT-native report images (3D / E-plane / H-plane).

    Export JPGs from solved data without rebuilding, solving, saving or changing geometry.
    On an adopted window, select the active HFSS project/design and a new local output path.
    Read-only grants allow saved reports by name. Creating reports with ``report_specs``
    or ``plots`` needs an idle guarded gRPC window and unused plot names.
    ``frequency`` accepts a solved frequency such as ``10GHz``. No Builder approval is involved.

    Pass ``report_name`` to export an already-saved report (for example the
    operator's ``Gain Plot1`` with its 5-degree sampling, dual traces and axes)
    exactly as saved. When ``report_name`` is set, ``plots`` is ignored.

    Each ``report_specs`` object supplies the AEDT report fields (``name``, ``expressions``,
    ``report_category``, ``plot_type``, ``setup_sweep_name``, ``variations``,
    ``primary_sweep_variable``, optional ``secondary_sweep_variable`` and
    ``context``). It creates and exports native reports without arbitrary code
    or builder approval, then removes the temporary reports.

    A spec may also contain ``overlay_specs``: each overlay report is created,
    its trace data is copied with native ``CopyTracesData`` and pasted into the
    base report with ``PasteTraces``. This permits a single native report image
    with traces that use different primary sweeps (E-plane Theta + H-plane Phi).

    ``keep_report=True`` keeps the created report after export and returns its
    name under ``kept_report``. Save the project, reopen it and export that saved
    report by ``report_name`` to clear AEDT's pasted-trace selection highlight;
    without the reopen the live base trace can be rendered dimmer than the
    imported trace in non-graphical exports.
    """
    _reject_guard_state_path(project_path, "project path")
    _reject_guard_state_path(output_dir, "report image output")
    if (pid is None) == (port is None):
        raise ValueError("report image export needs exactly one explicit AEDT pid or grpc port")
    from aedt_guard.adoption import active
    borrowed = await asyncio.to_thread(active, _target(pid, port))
    if not borrowed:
        opened = await _worker_call(
            "open_project",
            pid=pid,
            port=port,
            arguments={"project_path": project_path, "design_name": design_name},
            timeout=timeout if timeout is not None else 600.0,
        )
        if not isinstance(opened, dict) or opened.get("opened") is False:
            return {"exported": False, "open_result": opened}
    result = await _worker_call(
        "export_report_image",
        pid=pid,
        port=port,
        arguments={
            "project_name": project_path,
            "design_name": design_name,
            "setup_name": setup_name,
            "output_dir": output_dir,
            "frequency": frequency,
            "plots": plots,
            "report_name": report_name or "",
            "report_specs": report_specs,
            "keep_report": keep_report,
            "width": width,
            "height": height,
        },
        timeout=timeout if timeout is not None else 900.0,
    )
    result["exported"] = bool(result.get("files"))
    return result


@mcp.tool()
async def wait_for_solve(
    project_name: str,
    design_name: str,
    setup_name: str = "",
    timeout_s: float | None = None,
    poll_interval_s: float = 5.0,
    pid: int | None = None,
    port: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Poll analysis status until the solver reports idle, timeout, or error.

    Returns one of ``idle`` / ``timeout`` / ``error``. ``idle`` means the
    desktop reported no running simulation; it is not convergence proof.
    """
    started_at = time.monotonic()
    interval = max(1.0, float(poll_interval_s))
    polls = 0
    while True:
        polls += 1
        try:
            last_status = await _worker_call(
                "analysis_status",
                pid=pid,
                port=port,
                arguments={
                    "project_name": project_name,
                    "design_name": design_name,
                    "setup_name": setup_name,
                },
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "error",
                "elapsed_s": round(time.monotonic() - started_at, 2),
                "poll_count": polls,
                "error": repr(exc)[:300],
            }
        if not bool(last_status.get("running", False)):
            return {
                "status": "idle",
                "elapsed_s": round(time.monotonic() - started_at, 2),
                "poll_count": polls,
                "last_status": last_status,
                "note": "Solver idle is not convergence proof; run finalize_solve "
                        "and verify the evidence before reporting results.",
            }
        if timeout_s is not None and time.monotonic() - started_at >= float(timeout_s):
            return {
                "status": "timeout",
                "elapsed_s": round(time.monotonic() - started_at, 2),
                "poll_count": polls,
                "last_status": last_status,
            }
        await asyncio.sleep(interval)


@mcp.tool()
def verify_artifacts(
    paths: list[str],
    min_rows: int = 1,
    freq_lo_ghz: float | None = None,
    freq_hi_ghz: float | None = None,
    freq_points_min: int | None = None,
) -> dict[str, Any]:
    """Check exported result files locally (no AEDT involved).

    Each file is checked for existence, readable non-empty rows, and — when
    the first column parses as frequencies — coverage of the requested
    ``freq_lo_ghz``/``freq_hi_ghz`` range and a minimum number of frequency
    points. Error codes: E_EXPORT_MISSING / E_EXPORT_UNREADABLE /
    E_EXPORT_EMPTY / E_FREQ_RANGE_LOW / E_FREQ_RANGE_HIGH / E_FREQ_POINTS.
    """
    results: dict[str, Any] = {}
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        entry: dict[str, Any] = {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": path.stat().st_size if path.is_file() else None,
            "ok": False,
            "errors": [],
        }
        if not entry["exists"]:
            entry["errors"].append("E_EXPORT_MISSING")
            results[str(path)] = entry
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            entry["errors"].append("E_EXPORT_UNREADABLE")
            results[str(path)] = entry
            continue
        lines = [
            ln for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith(("!", "#"))
        ]
        entry["rows"] = len(lines)
        if len(lines) < int(min_rows):
            entry["errors"].append("E_EXPORT_EMPTY")
        freqs = []
        for ln in lines:
            parts = re.split(r"[\s,]+", ln.strip())
            try:
                freqs.append(float(parts[0]))
            except (ValueError, IndexError):
                pass
        if freqs:
            entry["first_freq"] = min(freqs)
            entry["last_freq"] = max(freqs)
            if freq_lo_ghz is not None and entry["first_freq"] > float(freq_lo_ghz):
                entry["errors"].append("E_FREQ_RANGE_LOW")
            if freq_hi_ghz is not None and entry["last_freq"] < float(freq_hi_ghz):
                entry["errors"].append("E_FREQ_RANGE_HIGH")
            if freq_points_min is not None and len(freqs) < int(freq_points_min):
                entry["errors"].append("E_FREQ_POINTS")
        entry["ok"] = not entry["errors"]
        results[str(path)] = entry
    return {"files": results, "all_ok": all(v["ok"] for v in results.values())}


def _clear_stale_lock_impl(project_path: str, force: bool = False) -> dict[str, Any]:
    """Remove a stale ``*.aedt.lock`` only when its owner is provably gone.

    Fails closed: no recognizable owner PID, or an owner process that is still
    alive, means the lock is left untouched unless the caller explicitly
    understands the risk. ``force`` never deletes a lock whose owner is alive.
    """
    path = Path(project_path).expanduser().resolve()
    if path.suffix.lower() != ".aedt":
        path = path.with_suffix(".aedt")
    lock = Path(str(path) + ".lock")
    if not lock.exists():
        return {"cleared": False, "reason": "no_lock", "lock_path": str(lock)}
    owner_pid: int | None = None
    unstructured = False
    try:
        text = lock.read_text(encoding="utf-8", errors="replace")
        # AEDT lock files are "$begin 'ConnectionParameters' ... DesktopProcessID=NNN".
        # Parse the structured field first; a loose integer scan may pick up an
        # unrelated number (version/build/port) and misjudge the owner.
        structured = re.search(r"DesktopProcessID\s*=\s*(\d+)", text)
        if structured is None:
            structured = re.search(r"\b(?:ProcID|ProcessID|PID|pid)\s*[=:]\s*(\d+)", text)
        if structured is not None:
            owner_pid = int(structured.group(1))
        else:
            loose = re.search(r"\b\d{3,10}\b", text)
            if loose is not None:
                owner_pid = int(loose.group())
                unstructured = True
    except Exception:
        owner_pid = None
    alive: bool | None = None
    if owner_pid is not None:
        try:
            import psutil
            alive = bool(psutil.pid_exists(owner_pid))
        except ImportError:
            alive = None
        if alive:
            return {
                "cleared": False,
                "reason": "owner_alive",
                "owner_pid": owner_pid,
                "lock_path": str(lock),
                "pid_source": "unstructured_guess" if unstructured else "lock_metadata",
                "note": "refusing to delete a lock whose owner process is alive",
            }
        if alive is None:
            return {
                "cleared": False,
                "reason": "owner_unknown_state",
                "owner_pid": owner_pid,
                "lock_path": str(lock),
                "note": "could not verify the owner process state; use force to override",
            }
    elif not force:
        return {
            "cleared": False,
            "reason": "unknown_owner",
            "lock_path": str(lock),
            "note": "lock content has no recognizable PID; use force=True to delete",
        }
    try:
        lock.unlink()
        return {"cleared": True, "removed_path": str(lock), "owner_pid": owner_pid}
    except OSError as exc:
        return {"cleared": False, "reason": "delete_failed", "error": repr(exc)[:200]}


@mcp.tool()
def clear_stale_lock(project_path: str, force: bool = False) -> dict[str, Any]:
    """Remove a stale ``*.aedt.lock`` only when its owner is provably gone.

    The action is written to the guard-wide audit log, including the refused cases.
    """
    result = _clear_stale_lock_impl(project_path, force)
    _audit_worker_call(
        "clear_stale_lock",
        pid=None,
        port=None,
        arguments={"project_path": project_path, "force": force},
        outcome="allowed" if result.get("cleared") else "refused",
        detail=json.dumps(
            {
                "cleared": result.get("cleared"),
                "owner_pid": result.get("owner_pid"),
                "reason": result.get("reason"),
            },
            ensure_ascii=False,
        ),
    )
    return result


@mcp.tool()
def acquire_campaign_lock(campaign_dir: str, holder: str, timeout_s: float = 0.0) -> dict[str, Any]:
    """Create ``campaign.lock`` for exclusive campaign ownership (opt-in).

    Returns immediately with ``acquired`` false when the lock is held by
    someone else and no timeout is given; with a positive ``timeout_s`` it
    retries until the deadline. Lock files are only advisory here — the
    worker-side enforcement is a separate integration step.
    """
    directory = Path(campaign_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / "campaign.lock"
    started = time.monotonic()
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing: dict[str, Any] = {}
            try:
                text = lock.read_text(encoding="utf-8", errors="replace")
                existing = json.loads(text) if text.strip().startswith("{") else {"raw": text[:200]}
            except Exception:
                existing = {"raw": "unreadable"}
            if timeout_s > 0 and time.monotonic() - started < float(timeout_s):
                time.sleep(min(1.0, float(timeout_s)))
                continue
            return {
                "acquired": False,
                "reason": "held_by_other",
                "existing": existing,
                "lock_path": str(lock),
            }
        else:
            payload = {
                "holder": str(holder),
                "pid": os.getpid(),
                "acquired_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            os.write(fd, json.dumps(payload).encode("utf-8"))
            os.close(fd)
            return {
                "acquired": True,
                "lock_path": str(lock),
                "holder": str(holder),
                "pid": os.getpid(),
            }


@mcp.tool()
def release_campaign_lock(campaign_dir: str, holder: str) -> dict[str, Any]:
    """Release a campaign lock acquired by the same holder."""
    lock = Path(campaign_dir).expanduser().resolve() / "campaign.lock"
    if not lock.exists():
        return {"released": False, "reason": "no_lock"}
    try:
        payload = json.loads(lock.read_text(encoding="utf-8", errors="replace"))
        current = payload.get("holder")
    except Exception:
        current = None
    if current is not None and str(current) != str(holder):
        return {"released": False, "reason": "holder_mismatch", "existing_holder": current}
    try:
        lock.unlink()
        return {"released": True}
    except OSError as exc:
        return {"released": False, "reason": "delete_failed", "error": repr(exc)[:200]}


# --------------------------------------------------------------------------
# Guarded-workflow layer (v1.6): design spec, evaluation, guarded runs
# --------------------------------------------------------------------------

CAMPAIGN_DEFAULT_ROOT = os.environ.get(
    "AEDT_CAMPAIGN_ROOT", r"D:\AgentAEDT_Collab\campaigns"
)


def _campaign_paths(campaign_dir: str) -> dict[str, Path]:
    root = Path(campaign_dir or CAMPAIGN_DEFAULT_ROOT).expanduser().resolve()
    return {
        "root": root,
        "spec": root / "design_spec.json",
        "db": root / "campaign.sqlite",
        "runs": root / "runs",
    }


def _load_campaign(campaign_dir: str) -> tuple[dict[str, Any], dict[str, Path]]:
    paths = _campaign_paths(campaign_dir)
    if not paths["spec"].is_file():
        raise SpecError(
            f"no design_spec.json under {paths['root']}; call spec_create first"
        )
    return load_spec(paths["spec"]), paths


def _campaign_write(fn):
    """Serialize registration and spec changes, never the simulation itself."""
    @wraps(fn)
    def registered(campaign_dir, *args, **kwargs):
        paths = _campaign_paths(campaign_dir)
        with file_lock(paths["root"] / "submission.lock"):
            return fn(campaign_dir, *args, **kwargs)
    return registered


@mcp.tool()
@_campaign_write
def spec_create(
    campaign_dir: str,
    project: str,
    design_type: str,
    frequency_ghz: list[float],
    metrics: list[dict[str, Any]],
    evaluation: dict[str, Any] | None = None,
    execution_policy: dict[str, Any] | None = None,
    objectives: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Create the versioned design specification for one campaign (v1.6)."""
    spec = new_spec(
        project,
        design_type,
        frequency_ghz,
        metrics,
        evaluation=evaluation,
        execution_policy=execution_policy,
        objectives=objectives,
    )
    paths = _campaign_paths(campaign_dir)
    paths["root"].mkdir(parents=True, exist_ok=True)
    save_spec(spec, paths["spec"])
    with Store(paths["db"]) as store:
        store.add_spec_version(spec, reason="initial spec", approver="spec_create")
    return {"spec_path": str(paths["spec"]), "spec": spec}


@mcp.tool()
def spec_get(campaign_dir: str) -> dict[str, Any]:
    """Return the current design specification and its version history."""
    spec, paths = _load_campaign(campaign_dir)
    with Store(paths["db"]) as store:
        versions = [
            dict(row)
            for row in store.connection.execute(
                "SELECT version, reason, approver, created_utc FROM spec_versions "
                "WHERE project=? ORDER BY version",
                (spec["project"],),
            )
        ]
    return {"spec_path": str(paths["spec"]), "spec": spec, "versions": versions}


@mcp.tool()
@_campaign_write
def spec_update_with_approval(
    campaign_dir: str,
    changes: dict[str, Any],
    reason: str,
    approver: str,
) -> dict[str, Any]:
    """Apply a spec change only with an explicit reason and approver (v1.6)."""
    spec, paths = _load_campaign(campaign_dir)
    updated = update_spec(spec, changes, reason=reason, approver=approver)
    save_spec(updated, paths["spec"])
    with Store(paths["db"]) as store:
        store.add_spec_version(updated, reason=reason, approver=approver)
    return {
        "spec_path": str(paths["spec"]),
        "version": updated["version"],
        "history_entry": updated["history"][-1],
        "spec": updated,
    }


@mcp.tool()
def campaign_context(campaign_dir: str, limit: int = 5) -> dict[str, Any]:
    """Return the machine-generated status summary for one campaign (v1.6)."""
    spec, paths = _load_campaign(campaign_dir)
    with Store(paths["db"]) as store:
        runs = store.list_runs(spec["project"], limit=int(limit))
        counts = store.counts()
    latest = None
    if runs:
        latest = {
            "run_id": runs[0]["run_id"],
            "status": runs[0]["status"],
            "created_utc": runs[0]["created_utc"],
            "params": json.loads(runs[0]["params_json"]),
        }
        with Store(paths["db"]) as store:
            detail = store.get_run(runs[0]["run_id"]) or {}
        metrics = {
            name: row.get("value") for name, row in (detail.get("metrics") or {}).items()
        }
        latest["metrics"] = metrics
        # Unmet hard constraints come from the stored pass flags, not from the
        # stage log, so a COMPLETED-but-infeasible run is reported correctly.
        unmet = [
            metric["id"]
            for metric in hard_metrics(spec)
            if (detail.get("metrics") or {}).get(metric["id"], {}).get("passed") == 0
        ]
        latest["unmet_constraints"] = unmet
    context = task_context(spec, latest)
    context["campaign_dir"] = str(paths["root"])
    context["counts"] = counts
    context["analysis_audit"] = audit_summary(paths["root"])
    context["recent_runs"] = [
        {"run_id": r["run_id"], "status": r["status"], "created_utc": r["created_utc"]}
        for r in runs
    ]
    return context


@mcp.tool()
def evaluate_exported_results(
    campaign_dir: str,
    s11: str,
    theta_cuts: dict[str, str] | None = None,
    phi_cut: str | None = None,
    frequency_ghz: float | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Evaluate already-exported artifacts against the campaign spec (v1.6)."""
    spec, paths = _load_campaign(campaign_dir)
    artifacts: dict[str, Any] = {"s11": s11, "theta_cuts": theta_cuts or {}}
    if phi_cut:
        artifacts["phi_cut"] = phi_cut
    if frequency_ghz is not None:
        artifacts["frequency_ghz"] = float(frequency_ghz)
    result = guard_evaluate(artifacts, spec)
    named = named_metrics(result, spec)
    result["named_metrics"] = named
    if run_id:
        with Store(paths["db"]) as store:
            store.add_metrics(run_id, named, hard_results(result, spec))
        result["stored_run_id"] = run_id
    return result


from aedt_guard.worker_adapter import GuardedAdapter as _GuardedAdapter


@mcp.tool()
@_campaign_write
def submit_guarded_run(
    campaign_dir: str,
    project_name: str,
    design_name: str,
    setup_name: str = "Setup1",
    params: dict[str, Any] | None = None,
    cuts: list[str] | None = None,
    timeout_s: float = 3600.0,
    poll_interval_s: float = 5.0,
    worker_timeout: float = 1800.0,
    pid: int | None = None,
    port: int | None = None,
    frequency_ghz: float | None = None,
    sweep_name: str | None = None,
    frequencies_ghz: list[float] | None = None,
    farfield_setup_name: str | None = None,
    extra_setups: list[str] | None = None,
    num_cores: int | None = None,
    num_tasks: int | None = None,
    num_gpus: int | None = None,
    *,
    campaign_id: str | None = None,
    candidate_id: str | None = None,
    purpose: str = "manual",
    source: str = "manual",
    optimizer: str = "",
    frequency_distribution: Literal["serial"] | None = None,
    one_shot_daemon: bool = False,
) -> dict[str, Any]:
    """Submit one guarded run and return immediately with its run_id (v1.6).

    The background runner performs preflight, submission, polling, save +
    solution-data verification, artifact export and evaluation, and only then
    marks the run COMPLETED. Query progress with ``get_run_status``.
    A concurrent retry with identical settings, candidate, campaign and target
    returns the in-flight run_id and reused=true without starting another job.
    Extra setups must be distinct explicit names registered at submission.
    ``frequency_distribution="serial"`` requests single-task HFSS frequency
    sweeps with shared-memory cores for each frequency. Use one_shot_daemon
    only for a dedicated per-attempt campaign, never for a shared queue.

    Optional campaign/candidate/purpose/source/optimizer provenance is recorded for the
    approver GUI (defaults to manual). It is not used by the solver.
    """
    spec, paths = _load_campaign(campaign_dir)
    from aedt_guard.provenance import record_run

    def _record_provenance(status: str, *, run_id: str = "", artifact_dir: str = "") -> dict[str, Any]:
        return record_run(
            builder_id="guarded_run",
            status=status,
            project=project_name,
            outdir=str(artifact_dir or campaign_dir),
            campaign_id=campaign_id or "",
            campaign_dir=campaign_dir,
            candidate_id=candidate_id or "",
            purpose=purpose or "manual",
            source=source or "manual",
            optimizer=optimizer or "",
            run_id=run_id,
        )

    target = _target(pid, port)
    for duration in (worker_timeout, poll_interval_s, timeout_s):
        if type(duration) not in (float, int) or not math.isfinite(duration) or duration <= 0:
            raise ValueError("worker_timeout, timeout_s and poll_interval_s must be finite and positive")
    try:
        extra_setups = validate_setup_scope(setup_name, extra_setups) or None
    except TokenError as exc:
        raise ValueError(str(exc)) from exc
    resolved_frequencies = resolve_frequencies(spec, frequencies_ghz)
    solver = resolve_solver_settings(
        spec,
        num_cores=num_cores,
        num_tasks=num_tasks,
        num_gpus=num_gpus,
        frequency_distribution=frequency_distribution,
        cpu_count=os.cpu_count(),
    )
    # Preserve ordinary legacy cache hits. Requests whose semantics changed
    # require receipts evaluated under the scoped contract.
    scoped_contract = {}
    if (spec["evaluation"].get("include_realized_gain_grid") or
            any(m["kind"] == "s11_bandwidth" or (m["kind"] == "s11" and (
                m["operator"] != "<=" or (m.get("band_ghz") or spec["frequency_ghz"]) != spec["frequency_ghz"]))
                for m in spec["metrics"])):
        scoped_contract = {"evaluation_revision": 2, "metrics": spec["metrics"],
                           "evaluation": spec["evaluation"], "band": spec["frequency_ghz"]}
    cache_key = _cache_key(
        **scoped_contract,
        project=project_name,
        design=design_name,
        setup=setup_name,
        spec_version=spec["version"],
        params=params or {},
        cuts=cuts or ["theta_phi0", "phi_theta90"],
        frequency_ghz=frequency_ghz,
        frequencies_ghz=resolved_frequencies,
        sweep_name=sweep_name,
        farfield_setup_name=farfield_setup_name,
        extra_setups=extra_setups,
        **({"frequency_distribution": solver["frequency_distribution"]}
           if "frequency_distribution" in solver else {}),
    )
    fingerprint = spec_digest(spec)
    request_key = _cache_key(cache_key=cache_key, spec=fingerprint, target=target.key,
                             solver=solver, candidate=candidate_id, campaign=campaign_id)
    with Store(paths["db"]) as store:
        cached = store.find_completed_by_cache_key(spec["project"], cache_key)
        # New receipts are bound to the full spec. A re-created v1 may have
        # different goals or constraints even though its version is unchanged.
        if cached:
            receipt = paths["runs"] / cached["run_id"] / "run.json"
            if receipt.is_file():
                previous = json.loads(receipt.read_text(encoding="utf-8"))
                if previous.get("spec_sha256", fingerprint) != fingerprint:
                    cached = None
        if not cached:
            for current in store.pending_by_cache_key(spec["project"], cache_key):
                receipt = paths["runs"] / current["run_id"] / "run.json"
                if not receipt.is_file():
                    continue
                previous = json.loads(receipt.read_text(encoding="utf-8"))
                if previous.get("request_key") == request_key:
                    return {**current, "reused": True, "cached": False,
                            "status": "QUEUED" if current["status"] == "CREATED" else current["status"],
                            "solver_settings": solver, "spec_version": spec["version"],
                            "frequencies_ghz": resolved_frequencies,
                            "note": "matching run already registered; poll this run_id instead of resubmitting"}
    if cached is not None:
        _record_provenance(
            "completed",
            run_id=str(cached["run_id"]),
            artifact_dir=str(cached.get("artifact_dir") or ""),
        )
        return {
            "run_id": cached["run_id"],
            "status": "COMPLETED",
            "cached": True,
            "spec_version": spec["version"],
            "metrics": {
                name: row.get("value") for name, row in (cached.get("metrics") or {}).items()
            },
            "metric_checks": {
                name: row.get("passed") for name, row in (cached.get("metrics") or {}).items()
            },
            "artifact_dir": cached.get("artifact_dir"),
            "note": "identical parameters and spec version already completed; no solve started",
        }
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    while (paths["runs"] / run_id).exists():
        run_id = f"{run_id}-{uuid.uuid4().hex[:8]}"
    runs_root = paths["runs"] / run_id
    artifact_dir = runs_root / "artifacts"
    runs_root.mkdir(parents=True, exist_ok=False)
    (runs_root / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "project": project_name,
                "design": design_name,
                "setup": setup_name,
                "spec_version": spec["version"],
                "spec_sha256": fingerprint,
                "request_key": request_key,
                "sweep_name": sweep_name,
                "extra_setups": extra_setups or [],
                "farfield_setup_name": farfield_setup_name,
                "params": params or {},
                "cuts": cuts or ["theta_phi0", "phi_theta90"],
                "frequency_ghz": frequency_ghz,
                "frequencies_ghz": resolved_frequencies,
                "solver_settings": solver,
                "created_utc": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    run_token = issue_token(
        paths["root"],
        run_id=run_id,
        project=project_name,
        design=design_name,
        setup=setup_name,
        extra_setups=extra_setups,
        ttl_s=max(float(timeout_s), 600.0) + 600.0,
    )

    def _registration_failed(error):
        with Store(paths["db"]) as store:
            store.set_status(run_id, "FAILED", notes=json.dumps([{
                "stage": "FAILED", "reason_code": "DISPATCH_FAILED", "submitted": False,
                "error": str(error)[:600],
            }]))

    adapter = _GuardedAdapter(
        pid=pid,
        port=port,
        project_name=project_name,
        design_name=design_name,
        setup_name=setup_name,
        cuts=list(cuts or ["theta_phi0", "phi_theta90"]),
        worker_timeout=worker_timeout,
        sweep_name=sweep_name,
        farfield_setup=farfield_setup_name,
        extra_setups=list(extra_setups or []),
        run_token=str(run_token),
        solver_settings=solver,
        client=worker_client,
    )

    request_payload = {
        "run_id": run_id,
        "spec_version": spec["version"],
        "spec_sha256": fingerprint,
        "project_name": project_name,
        "design_name": design_name,
        "setup_name": setup_name,
        "params": params or {},
        "cuts": list(cuts or ["theta_phi0", "phi_theta90"]),
        "frequency_ghz": frequency_ghz,
        "frequencies_ghz": resolved_frequencies,
        "sweep_name": sweep_name,
        "farfield_setup_name": farfield_setup_name,
        "extra_setups": list(extra_setups or []),
        "solver_settings": solver,
        "run_token": str(run_token),
        "pid": pid,
        "port": port,
        "worker_timeout": worker_timeout,
        "timeout_s": timeout_s,
        "poll_interval_s": poll_interval_s,
    }
    try:
        queue = DaemonPaths(paths["root"]).ensure()
        with Store(paths["db"]) as store:
            store.add_run(
                run_id,
                spec["project"],
                spec["version"],
                {
                    **(params or {}),
                    "project_name": project_name,
                    "design_name": design_name,
                    "setup_name": setup_name,
                    "pid": pid,
                    "port": port,
                    **({"farfield_setup_name": farfield_setup_name}
                       if farfield_setup_name else {}),
                    **({"extra_setups": list(extra_setups)} if extra_setups else {}),
                },
                status="CREATED",
                artifact_dir=str(artifact_dir),
                cache_key=cache_key,
            )
    except Exception:
        revoke_token(run_token)
        raise
    try:
        queue.write_request(request_payload)
    except Exception as exc:
        revoke_token(run_token)
        _registration_failed(exc)
        raise
    try:
        daemon_ready = (_ensure_daemon(paths["root"], once=True) if one_shot_daemon
                        else _ensure_daemon(paths["root"]))
    except Exception:  # noqa: BLE001 - fall back to the in-process runner
        daemon_ready = False
    # A daemon may have accepted the request even if startup timed out. Never
    # run a second copy or revoke a token that the other executor now owns.
    if daemon_ready or not queue.claim(run_id, require_request=True):
        _record_provenance("queued", run_id=run_id, artifact_dir=str(artifact_dir))
        return {
            "run_id": run_id,
            "status": "QUEUED",
            "executor": "daemon",
            "artifact_dir": str(artifact_dir),
            "spec_version": spec["version"],
            "frequencies_ghz": resolved_frequencies,
            "solver_settings": solver,
            "note": "queued for the resident daemon; poll get_run_status until a terminal state",
        }

    def _execute_claimed_run() -> None:
        store = Store(paths["db"])
        def _on_completed(payload: dict[str, Any]) -> None:
            commit_best(
                paths["root"],
                {
                    "run_id": payload.get("run_id") or run_id,
                    "spec_version": spec["version"],
                    "metrics": payload.get("metrics") or {},
                    "params": payload.get("params") or {},
                    "feasible": bool(payload.get("feasible")),
                },
                spec,
            )

        try:
            runner = CampaignRunner(
                store=store,
                adapter=adapter,
                spec=spec,
                run_id=run_id,
                artifact_dir=artifact_dir,
                params=params or {},
                cuts=list(cuts or ["theta_phi0", "phi_theta90"]),
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                frequency_ghz=frequency_ghz,
                frequencies=resolved_frequencies,
                on_completed=_on_completed,
            )
            runner.run()
        except Exception as exc:  # noqa: BLE001 - a dead thread must still be visible
            try:
                store.set_status(
                    run_id,
                    "FAILED",
                    notes=json.dumps([{"stage": "FAILED", "error": str(exc)[:600]}]),
                )
            except Exception:
                pass
        finally:
            store.close()

    def _release_claim() -> None:
        try:
            queue.drop_request(run_id)
        finally:
            queue.release(run_id)
            revoke_token(run_token)

    def _run_in_background() -> None:
        try:
            _execute_claimed_run()
        finally:
            _release_claim()

    thread = threading.Thread(target=_run_in_background, name=f"guarded-{run_id}", daemon=True)
    try:
        thread.start()
    except Exception as exc:
        _release_claim()
        _registration_failed(exc)
        raise
    _record_provenance("running", run_id=run_id, artifact_dir=str(artifact_dir))
    return {
        "run_id": run_id,
        "status": "RUNNING",
        "artifact_dir": str(artifact_dir),
        "spec_version": spec["version"],
        "frequencies_ghz": resolved_frequencies,
        "solver_settings": solver,
        "note": "background runner started; poll get_run_status until a terminal state",
    }


@mcp.tool()
def get_run_status(campaign_dir: str, run_id: str | None = None) -> dict[str, Any]:
    """Return the persisted status, stage log and metrics of one run (v1.6)."""
    spec, paths = _load_campaign(campaign_dir)
    with Store(paths["db"]) as store:
        if run_id is None:
            runs = store.list_runs(spec["project"], limit=1)
            if not runs:
                return {"run_id": None, "status": None, "note": "no runs recorded"}
            run_id = runs[0]["run_id"]
        detail = store.get_run(run_id)
        if detail is None:
            return {"run_id": run_id, "status": None, "note": "unknown run_id"}
        stage_log: list[dict[str, Any]] = []
        if detail.get("notes"):
            try:
                stage_log = json.loads(detail["notes"])
            except json.JSONDecodeError:
                stage_log = [{"stage": detail.get("status"), "note": detail["notes"]}]
    solver_settings = next((stage["solver_settings"] for stage in stage_log
                            if isinstance(stage, dict) and stage.get("stage") == "PREPARED"
                            and isinstance(stage.get("solver_settings"), dict)), None)
    run_json = paths["runs"] / run_id / "run.json"
    if solver_settings is None and run_json.is_file():
        try:
            solver_settings = json.loads(run_json.read_text(encoding="utf-8")).get("solver_settings")
        except (json.JSONDecodeError, OSError):
            solver_settings = None
    allocation = next((stage["resource_allocation"] for stage in stage_log
                       if isinstance(stage, dict) and "resource_allocation" in stage), None)
    refusal = next((stage for stage in stage_log if isinstance(stage, dict)
                    and stage.get("reason_code") and stage.get("submitted") is False), None)
    return {
        "run_id": run_id,
        "status": detail["status"],
        **({"resource_allocation": allocation} if allocation else {}),
        **({"reason_code": refusal["reason_code"], "refused": True, "executed": False,
            "reason": refusal.get("error")} if refusal else {}),
        "params": detail["params"],
        "artifact_dir": detail["artifact_dir"],
        "solver_settings": solver_settings,
        "created_utc": detail["created_utc"],
        "updated_utc": detail["updated_utc"],
        "metrics": {
            name: {"value": row.get("value"), "unit": row.get("unit"), "passed": row.get("passed")}
            for name, row in (detail.get("metrics") or {}).items()
        },
        "stage_log": stage_log,
        "terminal": detail["status"] in TERMINAL_STATUSES,
    }


def _ensure_daemon(campaign_root: Path, *, once: bool = False) -> bool:
    """Start the resident run daemon for this campaign when it is not running."""
    from aedt_guard.daemon import DaemonPaths

    paths = DaemonPaths(campaign_root)
    if paths.alive().get("alive"):
        return True
    if os.environ.get("AEDT_GUARD_NO_DAEMON"):
        return False
    script = Path(__file__).with_name("guard_daemon.py")
    if not script.is_file():
        return False
    paths.ensure()
    try:
        with paths.log.open("ab") as log:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(
                [sys.executable, str(script), "--campaign", str(paths.root), *(["--once"] if once else [])],
                cwd=str(script.parent),
                stdout=log,
                stderr=log,
                creationflags=flags,
            )
        return True
    except Exception:
        return False


def _cache_key(**fields: Any) -> str:
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@mcp.tool()
def archive_query(campaign_dir: str, limit: int = 20) -> dict[str, Any]:
    """Return the archived best candidate, Pareto front and ranked runs (v1.10)."""
    spec, paths = _load_campaign(campaign_dir)
    with Store(paths["db"]) as store:
        runs = store.list_runs(spec["project"], limit=int(limit))
        details = []
        for run in runs:
            detail = store.get_run(run["run_id"])
            if detail is None:
                continue
            metrics = {
                name: {"value": row.get("value"), "passed": row.get("passed")}
                for name, row in (detail.get("metrics") or {}).items()
            }
            details.append({
                "run_id": detail["run_id"],
                "status": detail["status"],
                "metrics": metrics,
                "feasible": is_feasible(metrics, spec),
                "params": detail["params"],
            })
    objectives = default_objectives(spec)
    ranked = rank(details, objectives)
    return {
        "campaign_dir": str(paths["root"]),
        "objectives": objectives,
        "best": read_best(paths["root"]),
        "pareto_front": pareto_front(details, objectives),
        "ranked": ranked,
    }


@mcp.tool()
def resume_guarded_run(
    campaign_dir: str,
    run_id: str,
    pid: int | None = None,
    port: int | None = None,
    cuts: list[str] | None = None,
    sweep_name: str | None = None,
    frequency_ghz: float | None = None,
    worker_timeout: float = 1800.0,
) -> dict[str, Any]:
    """Resume a crashed run from the save/export stage without re-solving (v1.9).

    Use this when the process that owned ``submit_guarded_run`` died after the
    solve (run stuck in SOLVING/SOLVED/EXPORTING). The solver is never started
    again here: the run is finished from the saved solution data, and it fails
    closed when that evidence is missing.
    """
    spec, paths = _load_campaign(campaign_dir)
    queue = DaemonPaths(paths["root"]).ensure()
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError("invalid run_id")
    if not queue.claim(run_id):
        return {"run_id": run_id, "status": "BUSY", "resumed": False,
                "note": "another executor owns this run; poll get_run_status"}
    handed_off = False
    try:
        with Store(paths["db"]) as store:
            detail = store.get_run(run_id)
        if not detail:
            raise ValueError(f"unknown run_id: {run_id}")
        stage = detail["status"]
        if stage not in {"SOLVING", "SOLVED", "EXPORTING", "VALIDATING"}:
            return {"run_id": run_id, "status": stage, "resumed": False,
                    "note": ("run already has a terminal verdict; inspect its stage log"
                             if stage in TERMINAL_STATUSES else "no confirmed submission to resume")}
        _target(pid, port)
        params = detail["params"]
        if not params.get("project_name") or not params.get("design_name"):
            raise ValueError("run metadata lacks project/design; cannot resume without them")
        if stage == "SOLVING" and (params.get("pid"), params.get("port")) != (pid, port):
            raise ValueError("verify solver activity on the original target before recovery")
        run_json = paths["runs"] / run_id / "run.json"
        original = json.loads(run_json.read_text(encoding="utf-8")) if run_json.is_file() else {}
        if (detail["spec_version"] != spec["version"] or original.get("run_id", run_id) != run_id
                or original.get("spec_sha256", spec_digest(spec)) != spec_digest(spec)):
            return {"run_id": run_id, "status": stage, "resumed": False,
                    "reason_code": "SPEC_MISMATCH", "note": "restore the original specification first"}
        for field, value in (("cuts", cuts), ("sweep_name", sweep_name), ("frequency_ghz", frequency_ghz)):
            if value is not None and field in original and original[field] != value:
                raise ValueError(f"{field} differs from the submitted run")
        payload = {
            "run_id": run_id, "spec_sha256": spec_digest(spec),
            "cuts": cuts or original.get("cuts"), "params": original.get("params", params),
            "frequency_ghz": original.get("frequency_ghz", frequency_ghz),
            "frequencies_ghz": original.get("frequencies_ghz"),
        }
        artifact_dir = Path(detail["artifact_dir"] or paths["runs"] / run_id / "artifacts")

        def _adapter(_payload):
            return _GuardedAdapter(
                pid=pid, port=port, project_name=params["project_name"], design_name=params["design_name"],
                setup_name=params.get("setup_name") or "Setup1", client=worker_client,
                cuts=payload["cuts"] or ["theta_phi0", "phi_theta90"], worker_timeout=worker_timeout,
                sweep_name=original.get("sweep_name", sweep_name),
                farfield_setup=original.get("farfield_setup_name", params.get("farfield_setup_name")),
                extra_setups=original.get("extra_setups", params.get("extra_setups")),
            )

        def _on_completed(result):
            commit_best(paths["root"], {
                "run_id": run_id, "spec_version": spec["version"], "metrics": result.get("metrics") or {},
                "params": result.get("params") or {}, "feasible": bool(result.get("feasible")),
            }, spec)

        def _resume_in_background():
            try:
                with Store(paths["db"]) as store:
                    try:
                        # Use exactly the daemon's submission and solver-idle checks.
                        executor = RunDaemon(
                            paths["root"], store_factory=Store, spec_loader=load_spec,
                            adapter_factory=_adapter,
                            runner_factory=lambda **kw: CampaignRunner(on_completed=_on_completed, **kw),
                        )
                        executor._execute(store, detail, payload)
                    except Exception as exc:
                        RunDaemon._stop(store, detail, "RESUME_ERROR", f"resume: {exc}"[:600])
            finally:
                queue.release(run_id)

        payload["extra_setups"] = original.get("extra_setups", params.get("extra_setups")) or []
        thread = threading.Thread(target=_resume_in_background, name=f"resume-{run_id}", daemon=True)
        thread.start()
        handed_off = True
        return {"run_id": run_id, "status": "RUNNING", "resumed_from": stage,
                "artifact_dir": str(artifact_dir),
                "note": "checking recovery evidence; no solve is started"}
    finally:
        if not handed_off:
            queue.release(run_id)


@mcp.resource("aedt://status")
def aedt_status() -> str:
    """Return discovery-only status without attaching to any AEDT process."""
    return json.dumps(
        {
            "connected": False,
            "selection_required": True,
            "sessions": _visible_sessions(),
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.resource("aedt://agent-instructions")
def agent_instructions() -> str:
    return DEBUG_INSTRUCTIONS if mcp.operator_debug else INSTRUCTIONS


def main() -> None:
    if not _DEBUG_REQUESTED:
        mcp.run()
        return

    from aedt_debug_mode import debug_workspace

    global worker_client, session_discovery, aedt_launcher
    workspace = debug_workspace()
    workspace.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ansys-aedt-debug-") as temporary:
        state = Path(temporary)
        os.environ.update({
            "AEDT_MCP_STATE_DIR": str(state),
            "AEDT_GUARD_BUILDERS": str(state / "builders.local.json"),
            "AEDT_APPROVAL_REQUESTS_DIR": str(state / "approval_requests"),
            "AEDT_MCP_ALLOW_UNMANAGED": "0",
            "AEDT_MCP_ALLOW_ARBITRARY_CODE": "0",
            "AEDT_ALLOW_UNGUARDED": "0",
            "AEDT_GUARD_ENFORCE": "0",
            "AEDT_GUARD_ALLOW_CREATE": "1",
            "AEDT_GUARD_ATTACH_OPEN": "0",
            "AEDT_GUARD_SEARCH_DIRS": str(workspace),
            "AEDT_GUARD_NO_DAEMON": "1",
        })
        os.environ.pop("AEDT_CAMPAIGN_ROOT", None)
        worker_client = WorkerClient(python_executable=sys.executable,
                                     log_dir=state / "worker_logs", working_dir=workspace)
        session_discovery = SessionDiscovery(worker_client=worker_client)
        aedt_launcher = AedtLauncher(worker_client=worker_client)
        mcp.operator_debug = True
        try:
            mcp.run(transport="stdio")
        finally:
            worker_client.close_all()


if __name__ == "__main__":
    main()




















