"""Operator consent and identity checks for one already-open Windows desktop."""
from __future__ import annotations

import ctypes
import math
import os
from pathlib import Path
import uuid

import psutil

from . import managed

SOURCE = "operator.adopted"


def _session(pid):
    session = ctypes.c_uint32()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(session)):
        raise ValueError("Cannot verify the Windows session")
    return session.value


def identity(pid: int, expected: float) -> dict:
    if type(pid) is not int or pid <= 0 or type(expected) not in (int, float) or not math.isfinite(expected) or expected <= 0:
        raise ValueError("Specify a PID and its exact create_time from guard_status")
    if os.name != "nt":
        raise ValueError("Window adoption requires an interactive Windows session")
    try:
        process = psutil.Process(pid)
        owner = process.username().casefold()
        session = _session(pid)
        if not owner or owner != psutil.Process().username().casefold() or session == 0 or session != _session(os.getpid()):
            raise ValueError("Only a window in your own Windows account and session can be adopted")
        created = process.create_time()
        if process.name().lower() != "ansysedt.exe" or created != expected:
            raise ValueError("The selected AEDT process has changed. Refresh guard_status")
        exe = Path(process.exe()).resolve(strict=True)
        if exe.name.lower() != "ansysedt.exe":
            raise ValueError("Unexpected AEDT executable")
        configured = os.environ.get("AEDT_INSTALL_DIR")
        if configured:
            path = Path(configured).expanduser()
            if path.name.lower() != "ansysedt.exe":
                path = path / "ansysedt.exe"
            if path.resolve() != exe:
                raise ValueError("This window belongs to a different configured AEDT installation")
        if any(arg.lower() == "-ng" for arg in process.cmdline()):
            raise ValueError("Only an interactive AEDT window can be adopted")
    except (OSError, psutil.Error) as exc:
        raise ValueError("Cannot verify the selected AEDT process and its owner") from exc
    return dict(pid=pid, create_time=created, owner=owner, session_id=session, exe=str(exe))


def confirm(info: dict, version: str) -> None:
    """Only the human at the target Windows desktop can approve this operation."""
    from aedt_close_watcher import get_aedt_window_state

    state = get_aedt_window_state(info["pid"])
    if not state.main_visible or state.busy_dialog:
        raise ValueError("A visible, available AEDT main window is required")
    text = (
        f"允许 Aster / AEDT MCP 接管已打开的窗口吗？\n\n"
        f"AEDT {version}     PID {info['pid']}\n{info['exe']}\n\n"
        "请核对 PID，仅在此窗口空闲时确认。接管后可读取已有工程和报告。"
        "确认空闲且支持 gRPC 时，还可按现有审批规则建模和仿真。\n\n"
        "授权仅限此进程和当前用户会话，共用此配置的工作进程也可使用。"
        "解除接管或退出此窗口后授权失效。接管不会替你保存或关闭窗口。"
    )
    # MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND
    if ctypes.windll.user32.MessageBoxW(None, text, "AEDT · 确认接管已有窗口", 0x10134) != 6:
        raise ValueError("Window adoption cancelled. No AEDT connection was opened")


def listeners(pid: int) -> set[int]:
    """Only consider a local endpoint with one provable owner. Never probe ports."""
    owners: dict[int, set] = {}
    local = set()
    try:
        for connection in psutil.net_connections(kind="tcp"):
            if connection.status != psutil.CONN_LISTEN or not connection.laddr:
                continue
            host, port = connection.laddr[:2]
            owners.setdefault(port, set()).add(connection.pid)
            if host in {"127.0.0.1", "0.0.0.0", "::", "::1", "::ffff:127.0.0.1"}:
                local.add(port)
    except (OSError, psutil.Error) as exc:
        raise ValueError("Cannot verify local AEDT listener ownership") from exc
    return {port for port in local if owners[port] == {pid} and 0 < port <= 65535}


def choose_port(pid, requested, launch, native_port, *, have_native):
    choices = {p for p in (requested, launch, native_port) if p is not None}
    if len(choices) > 1:
        raise ValueError("The selected port conflicts with the AEDT window")
    if not choices and have_native:
        return None  # The existing COM window needs no inferred endpoint.
    try:
        owned = listeners(pid)
    except ValueError:
        if have_native and requested is None:
            return None
        raise
    if choices:
        port = choices.pop()
        if type(port) is not int or port not in owned:
            # Some installations list the same port for several AEDT processes.
            # An independently verified COM handle needs no network connection.
            if have_native and requested is None:
                return None
            raise ValueError("The selected window does not uniquely own the requested local port")
        return port
    if len(owned) != 1:
        raise ValueError("No unambiguous local gRPC listener or registered COM window. "
                         "Check this window's gRPC port and specify grpc_port. No new AEDT was launched")
    return owned.pop()


def check_identity(record: dict, *, check_port: bool = True) -> None:
    info = identity(record["pid"], record["create_time"])
    if any(record.get(k) != v for k, v in info.items()):
        raise ValueError("The adopted AEDT process identity has changed")
    if check_port and record.get("port") is not None and record["port"] not in listeners(record["pid"]):
        raise ValueError("Adopted AEDT listener ownership has changed")


def active(target, *, previous=None):
    """Match the exact registration, including after another broker revoked it."""
    records = managed._read()
    if target.kind == "pid":
        matches = [r for r in records if r["pid"] == target.value]
    else:
        matches = [r for r in records if r.get("port") == target.value]
    for record in matches:
        if record.get("source") != SOURCE:
            continue
        if not managed._is_alive(record):
            continue
        if previous is not None and previous != record:
            raise ValueError("AEDT adoption changed. Release this connection and reconnect")
        if (not record.get("adoption_id") or record.get("adoption_verified") is not True
                or record.get("verified") is not False or record.get("access") not in {"guarded", "read_only"}
                or (record.get("access") == "guarded" and not record.get("port"))):
            raise ValueError("Incomplete AEDT adoption record")
        check_identity(record)
        return record
    if previous is not None:
        raise ValueError("AEDT adoption expired or was released. Release this connection")
    return None


def register(info, port, version, access):
    # Previously started brokers only understand 'verified'. They must refuse
    # this target instead of treating it as their own unrestricted launch.
    record = dict(info, source=SOURCE, port=port, version=version, non_graphical=False,
                  verified=False, adoption_verified=True, name="ansysedt.exe", recorded_utc=managed._now(),
                  access=access, adoption_id=uuid.uuid4().hex)
    with managed._locked():
        current = managed._read(strict=True)
        check_identity(record)
        for other in current:
            if other["pid"] == info["pid"] and other["create_time"] == info["create_time"]:
                raise ValueError("This AEDT process is already registered. Refresh guard_status")
            if port and other.get("port") == port and managed._is_alive(other):
                raise ValueError("This port is already registered to another session")
        # Do not prune or rewrite the attributes of any other live session.
        managed._write([r for r in current if r["pid"] != info["pid"]] + [record])
    return record


def forget(pid: int, expected: float) -> bool:
    with managed._locked():
        current = managed._read(strict=True)
        for record in current:
            if record["pid"] != pid or record["create_time"] != expected:
                continue
            if record.get("source") != SOURCE:
                raise ValueError("Only an operator-adopted window can be released this way")
            check_identity(record, check_port=False)
            managed._write([r for r in current if r is not record])
            return True
    return False


def solver_running(native) -> bool | None:
    # The PyAEDT property is unavailable before 2023 R2. Never assume idle.
    try:
        value = native.AreThereSimulationsRunning()
    except Exception:
        return None
    if type(value) not in (int, float, bool) or not math.isfinite(value) or value < 0:
        return None
    return bool(value)


def open_window(target, arguments, version, record, factory):
    """Verify the exact window first. Publish consent only after a successful handshake."""
    from . import existing_desktop as existing
    from pyaedt_backend import _pid_launch_hints

    if record is None:
        info = identity(target.value, arguments.get("expected_create_time"))
        if any(r["pid"] == info["pid"] and r["create_time"] == info["create_time"]
               for r in managed._read(strict=True)):
            raise ValueError("This AEDT window is already registered. Use connect_to_aedt")
        requested = arguments.get("grpc_port")
        if requested is not None and (type(requested) is not int or not 0 < requested <= 65535):
            raise ValueError("Invalid gRPC port")
        confirm(info, version)
        check_identity(info)
    else:
        if version != record.get("version"):
            raise ValueError("The configured AEDT version does not match the adopted window")
        info = record
        requested = record["port"]

    pid = info["pid"]
    native = existing.find_running_desktop(pid, version)
    if native is not None and solver_running(native) is True:
        raise ValueError("A simulation is running. Leave this window open and retry after it finishes")
    if record and requested is None:
        if native is None:
            raise ValueError("The registered Windows object is unavailable. Release and confirm again")
        port = None  # Do not silently upgrade an existing COM grant to gRPC.
    else:
        port = choose_port(pid, requested, _pid_launch_hints(pid)[0],
                           existing.native_grpc_port(native) if native is not None else None,
                           have_native=native is not None)
    desktop = None
    try:
        if port is not None:
            desktop = factory(version=version, non_graphical=False, new_desktop=False,
                              close_on_exit=False, machine="localhost", port=port,
                              _adopt_owner=(pid, info["create_time"]))
            native = desktop.odesktop
            actual_port = existing.native_grpc_port(native)
            if (desktop.aedt_process_id != pid or desktop.port != port
                    or (actual_port is not None and actual_port != port)):
                raise ValueError("The connected desktop does not match the requested PID and port")
        existing._check_native(native, pid, version)
        busy = solver_running(native)
        if busy is True:
            raise ValueError("A simulation is running. Leave this window open and retry after it finishes")
        if record is None:
            access = "guarded" if desktop is not None and busy is False else "read_only"
            record = register(info, port, version, access)
        else:
            active(target, previous=record)
        return record, desktop, native, busy
    except Exception:
        if desktop is not None:
            desktop.release_desktop(close_projects=False, close_on_exit=False)
        raise


def status(record, running):
    return {"adopted": True, "pid": record["pid"], "port": record["port"],
            "create_time": record["create_time"],
            "access": "read_only" if running is None else record["access"],
            "solver_running": running, "owns_desktop": False}


def dispatch(record, native, target, command, arguments):
    """Keep window ownership with the user, including during broker shutdown."""
    from .existing_desktop import READ_COMMANDS, _check_native, needs_report_creation, read_existing

    if command in {"abort_analysis", "close_projects", "clear_aedt", "run_python_script",
                   "run_python_code", "export_saved_fields", "export_saved_results"}:
        raise ValueError(f"{command} is unavailable on an operator-owned window")
    _check_native(native, record["pid"], record["version"])
    running = solver_running(native)
    current = status(record, running)
    if running is True and command not in {"analysis_status", "maxwell_get_analysis_status"}:
        raise ValueError("A simulation is running. Leave the window open and wait for it to finish")
    if command == "adopt_aedt_session":
        return {**current, "connected": True, "aedt_version": record["version"]}
    # Saved reports use the native reader. Generating plots needs the HFSS postprocessor
    # and the effective grant (an unknown solver state downgrades a guarded grant).
    if (command == "export_report_image" and current["access"] == "guarded"
            and needs_report_creation(arguments)):
        if arguments.get("report_name") and not arguments.get("report_specs"):
            raise ValueError("Omit keep_report when exporting an existing report_name")
        return None
    if command in READ_COMMANDS:
        result = read_existing(native, pid=record["pid"], port=record["port"], version=record["version"],
                               target=target, command=command, arguments=arguments)
        return {**result, **current}
    if current["access"] != "guarded":
        raise ValueError("This window is read-only. Use read_existing_report to inspect saved plots. "
                         "Guarded edits require gRPC and a confirmed idle desktop")
    return None  # The normal worker still enforces Builder, project and solve policy.
