from __future__ import annotations

import hashlib
import math
import os
import threading
import time
from contextlib import contextmanager
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from aedt_target import AedtTarget
from maxwell_capabilities import MAXWELL_COMMANDS, MaxwellCapabilities
from pyaedt_capabilities import (
    OFFICIAL_BACKEND_COMMANDS,
    BuilderPreflightError,
    CapabilityError,
    OfficialCapabilities,
    require_idle_desktop,
)


class BackendCommandError(ValueError):
    def __init__(self, message, *, code="invalid_command"):
        super().__init__(message)
        self.code = code


_DESKTOP_COMMANDS = {
    "ping",
    "project_info",
    "close_projects",
} | OFFICIAL_BACKEND_COMMANDS | MAXWELL_COMMANDS
_HFSS_COMMANDS = {
    "create_hfss_design",
    "start_analysis",
    "analysis_status",
    "build_wr90_waveguide",
    "abort_analysis",
    # v1.5 guarded-workflow extensions (additive)
    "preflight_design",
    "finalize_solve",
    "export_farfield_report",
    "export_saved_fields",
    "export_saved_results",
    "export_report_image",
    "set_infinite_sphere",
}
_SOLUTION_TYPES = {
    "DrivenModal": "Modal",
    "DrivenTerminal": "Terminal",
    "Modal": "Modal",
    "Terminal": "Terminal",
    "SBR+": "SBR+",
    "Transient": "Transient",
    "Eigenmode": "Eigenmode",
}


_ATTACH_LOCK = threading.RLock()
_AUDITED_PYAEDT_VERSION = "1.12.0"
# Source bytes in the reviewed PyPI pyaedt-1.12.0-py3-none-any wheel. The
# attach hooks rely on private branches, including the local-only port check.
_AUDITED_PYAEDT_SOURCES = {
    "desktop.py": "09ec66c9ba85f805d96516d6f9fb3a46f063a7af30103e71129e716036238eb8",
    "internal/grpc_plugin_dll_class.py": "022d3b8c6a836e563fd47beec7c23f5d0e2b9134ccd97e279cd03bce6bd45957",
    "generic/settings.py": "5e9f6acee9f55df9d852b360a017aa23c2469f1306d1a66cb1d3900556a8a428",
    "application/design.py": "9ae904aace15dfe5586fd2872e42673f367b5aac3a5addac061d508a9c1c4b32",
    "generic/design_types.py": "b4cbe20a3a465a87a64efd1175b71fb71caf2f362739295590042facd7eed0ae",
}


def _clear_design_reports(app: Any) -> int:
    """Delete every report plot in the *campaign copy* of the design; returns how many were removed.

    Inherited plots from the reference project are what makes PyAEDT's PostProcessor enumerate traces it
    cannot resolve, printing 'Solution is not a property name' into AEDT's message window on every
    measurement. The campaign project copy is disposable, so cleaning it is the honest place to stop it.
    """
    try:
        design = getattr(app, "odesign", None)
        if design is None:
            return 0
        reporter = design.GetModule("ReportSetup")
        names = [str(name) for name in (reporter.GetAllReportNames() or [])]
        if not names:
            return 0
        reporter.DeleteReports(names)
        return len(names)
    except Exception:  # noqa: BLE001 - cleanup must never fail a run
        return 0


def _drop_report(post: Any, name: str) -> None:
    """Best-effort deletion of a report the guard itself created.

    PyAEDT's PostProcessor walks every plot it finds and probes a 'Solution' property on each trace;
    a plot the guard leaves behind makes AEDT print a script-macro error on every later job. Deleting
    our own reports after exporting the CSV keeps that noise away and leaves user reports untouched.
    """
    delete = getattr(post, "delete_report", None)
    if not callable(delete):
        return
    try:
        delete(name)
    except Exception:  # noqa: BLE001 - cleanup must never fail a measurement
        pass


def _style_report_traces(report: Any, trace_count: int) -> bool:
    """Give live and pasted/imported traces the same solid visual weight.

    AEDT renders pasted static traces with its light default style; without an
    explicit style the overlay trace looks half-transparent next to the live
    trace.  Keep a distinguishable palette but set every trace to the same
    solid width so both curves are equally readable.
    """
    colors = [(0, 128, 0), (0, 150, 220), (210, 70, 45), (120, 80, 200)]
    try:
        traces = list(getattr(report, "traces", []) or [])
    except Exception:  # noqa: BLE001 - styling is best-effort
        return False
    if not traces:
        return False
    applied = False
    for index, trace in enumerate(traces):
        setter = getattr(trace, "set_trace_properties", None)
        if not callable(setter):
            continue
        try:
            setter(style="Solid", width=3, color=colors[index % len(colors)])
            applied = True
        except Exception:  # noqa: BLE001 - keep exporting even if styling fails
            continue
    return applied


def _resolve_report_name(report: Any) -> str:
    """Return the identifier ``export_report_to_csv`` expects.

    PyAEDT returns different report classes per category: a ``FarField`` report
    (2026 R1) exposes ``plot_name`` and has no ``name`` attribute, so falling
    back to ``str(report)`` produces a label that makes ``ExportToFile`` fail.
    """
    if isinstance(report, str) and report.strip():
        # some PyAEDT versions return the report name directly
        return report.strip()
    if isinstance(report, (list, tuple)):
        for item in report:
            try:
                return _resolve_report_name(item)
            except BackendCommandError:
                continue
        raise BackendCommandError(
            "report list contained no resolvable report name"
        )
    for attribute in ("name", "plot_name", "internal_plot_name", "_saved_root_name"):
        try:
            value = getattr(report, attribute, None)
        except Exception:  # noqa: BLE001 - vendor properties can raise
            continue
        if isinstance(value, str) and value.strip():
            return value
    raise BackendCommandError(
        "could not resolve the report name (tried name/plot_name/"
        "internal_plot_name/_saved_root_name); got "
        f"{type(report).__name__}: {repr(report)[:160]}"
    )


def _existing_target_owner(kwargs: Mapping[str, Any]) -> tuple[int, float]:
    """Prove the explicit local target exists without invoking a vendor client."""
    import psutil

    pid, port = kwargs.get("aedt_process_id"), kwargs.get("port")
    if kwargs.get("new_desktop") is not False or bool(pid) == bool(port):
        raise BackendCommandError("attach requires new_desktop=False and exactly one explicit PID or port")
    if kwargs.get("machine") not in (None, "", "localhost", "127.0.0.1", "::1"):
        raise BackendCommandError("this attach-only broker supports local AEDT targets only")
    if pid:
        if type(pid) is not int or pid <= 0:
            raise BackendCommandError("invalid explicit AEDT PID")
    else:
        if type(port) is not int or not 0 < port <= 65535:
            raise BackendCommandError("invalid explicit AEDT port")
        try:
            owners = set()
            for connection in psutil.net_connections(kind="tcp"):
                address = connection.laddr
                address_port = getattr(address, "port", None)
                if address_port is None and isinstance(address, tuple) and len(address) >= 2:
                    address_port = address[1]
                if str(connection.status).upper() == "LISTEN" and address_port == port:
                    if type(connection.pid) is not int or connection.pid <= 0:
                        raise BackendCommandError("listener owner is unknown; use a verified explicit AEDT PID")
                    owners.add(connection.pid)
            if len(owners) != 1:
                raise BackendCommandError(
                    f"cannot prove a unique AEDT listener on port {port}; inspect sessions and use an explicit PID"
                )
            pid = owners.pop()
        except BackendCommandError:
            raise
        except Exception as exc:
            raise BackendCommandError("cannot inspect listener ownership; use a verified explicit AEDT PID") from exc
    try:
        process = psutil.Process(pid)
        if process.name().lower() not in {"ansysedt.exe", "ansysedt"}:
            raise BackendCommandError(f"PID {pid} does not belong to AEDT")
        return pid, process.create_time()
    except BackendCommandError:
        raise
    except Exception as exc:
        raise BackendCommandError(f"cannot verify existing AEDT PID {pid}; no attach or launch was attempted") from exc


def _audited_desktop_module() -> Any:
    from importlib.metadata import distribution, version
    if version("pyaedt") != _AUDITED_PYAEDT_VERSION:
        raise BackendCommandError(
            f"attach-only protection was audited for PyAEDT {_AUDITED_PYAEDT_VERSION}; "
            "use that version or review the changed Desktop launch paths before enabling another version"
        )
    root = Path(distribution("pyaedt").locate_file("ansys/aedt/core")).resolve()
    for relative, digest in _AUDITED_PYAEDT_SOURCES.items():
        try:
            actual = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        except OSError as exc:
            raise BackendCommandError(f"Cannot verify PyAEDT source: {relative}") from exc
        if actual != digest:
            raise BackendCommandError(f"PyAEDT source differs from the audited wheel: {relative}")
    import ansys.aedt.core.desktop as desktop_module
    if (desktop_module.__version__ != _AUDITED_PYAEDT_VERSION
            or Path(desktop_module.__file__).resolve() != root / "desktop.py"):
        raise BackendCommandError("Imported PyAEDT Desktop does not match the audited installation")
    # This dedicated broker can share AEDT with other clients. Keep the 1.12
    # per-client release policy in effect through teardown, after construction.
    desktop_module.settings.release_own_handles_only = True
    if desktop_module.settings.release_own_handles_only is not True:
        raise BackendCommandError("Cannot restrict PyAEDT release to this broker's handles")
    return desktop_module


def _pid_launch_hints(pid: int) -> tuple[int | None, bool]:
    """Read the verified process's command line, without treating it as readiness.

    Windows socket enumeration may omit an AEDT listener. The explicit PID and
    its -grpcsrv argument let us make one attach-only handshake; the native
    result must still report the same PID and port before this factory returns.
    """
    import psutil
    try:
        command_line = psutil.Process(pid).cmdline()
    except Exception:
        return None, False
    if not isinstance(command_line, (tuple, list)):
        return None, False
    non_graphical = any(isinstance(value,str) and value.lower() == "-ng" for value in command_line)
    for index, argument in enumerate(command_line[:-1]):
        if isinstance(argument,str) and argument.lower() == "-grpcsrv":
            value = command_line[index+1]
            if isinstance(value,str) and value.isascii() and value.isdecimal() and 0 < int(value) <= 65535:
                return int(value), non_graphical
    return None, non_graphical


@contextmanager
def _attach_only_desktop(module: Any, kwargs: Mapping[str, Any], *,
                         verified_owner: tuple[int, float] | None = None,
                         grpc_port_hint: int | None = None, borrowed: bool = False,
                         reuse_only: Any = None):
    """Block the audited vendor fallback paths for this one Desktop constructor.

    PyAEDT 1.12 can set new_desktop=True when its own session discovery misses a
    port. Do not let a health check spawn AEDT. Restore methods on every exit;
    the broker serializes calls, and this process-local lock covers this patch.
    Arbitrary run_python_code calls are outside this narrow protection.
    """
    def require_local_settings():
        settings = module.settings
        # 1.12 skips _validate_port entirely in remote mode. This applies to
        # app and approved Builder constructors as well as the initial probe.
        if (settings.grpc_local is not True or settings.grpc_listen_all is not False
                or settings.remote_api is not False or settings.remote_rpc_session is not None
                or settings.use_lsf_scheduler is not False):
            raise BackendCommandError("remote/LSF settings are incompatible with this local attach-only broker")

    require_local_settings()
    cls = module.Desktop
    names = ("_validate_port", "_Desktop__initialize", "_Desktop__dispatch_win32", "_Desktop__run_student", "check_starting_mode")
    if reuse_only is not None:
        names += ("_check_if_initialized",)
    if not callable(getattr(module, "launch_aedt", None)) or any(not callable(getattr(cls, name, None)) for name in names):
        raise BackendCommandError("PyAEDT Desktop layout differs from the audited attach-only implementation")
    validated: tuple[Any, int] | None = None

    def refuse_launch(*args: Any, **options: Any):
        raise BackendCommandError("PyAEDT attempted a fallback launch; attach-only protection refused it")

    def require_cached_desktop(desktop: Any):
        # Design.__init__ calls Desktop(...). Reject a cache miss or another
        # cached Desktop before PyAEDT can create/open a project there.
        if desktop is not reuse_only or old["_check_if_initialized"](desktop) is not True:
            raise BackendCommandError("PyAEDT did not reuse the verified Desktop")
        return True

    def check_starting_mode(desktop: Any):
        if grpc_port_hint is not None:
            if desktop.new_desktop:
                refuse_launch()
            # Avoid a second vendor process/socket discovery. Its false
            # negatives can incorrectly select COM for an existing -ng server.
            desktop.port = grpc_port_hint
            desktop.is_grpc_api = True
            desktop._Desktop__starting_mode = "grpc"
            return
        return old["check_starting_mode"](desktop)

    def validate_port(desktop: Any):
        nonlocal validated
        validated = None
        require_local_settings()
        if desktop.new_desktop or not desktop.port:
            raise BackendCommandError("PyAEDT attempted to allocate a desktop or change the explicit attach target")
        if kwargs.get("port") and desktop.port != kwargs["port"]:
            raise BackendCommandError("PyAEDT changed the requested gRPC port")
        if grpc_port_hint is not None and desktop.port != grpc_port_hint:
            raise BackendCommandError("PyAEDT changed the verified PID's gRPC port hint")
        # Bypass vendor all_active_sessions(), whose false negatives otherwise
        # switch the constructor into launch mode. Socket ownership was proved.
        if verified_owner is not None:
            actual_owner = _existing_target_owner({"new_desktop": False, "aedt_process_id": verified_owner[0]})
            if actual_owner != verified_owner:
                raise BackendCommandError("AEDT process identity changed before the attach handshake")
            if borrowed and _existing_target_owner({"new_desktop": False, "port": desktop.port}) != verified_owner:
                raise BackendCommandError("The selected AEDT listener changed before the attach handshake")
        else:
            _existing_target_owner({"new_desktop": False, "port": desktop.port})
        validated = (desktop, desktop.port)
        return desktop.port

    def initialize(desktop: Any, new_desktop_required: bool | None = None):
        nonlocal validated
        require_local_settings()
        if desktop.new_desktop or new_desktop_required:
            refuse_launch()
        if not desktop.is_grpc_api:
            # __init_dotnet subsequently binds the ROT moniker for the exact PID.
            # Load COM utilities but skip CreateObject(version), which can create
            # an application if no registered active object remains.
            if not kwargs.get("aedt_process_id"):
                raise BackendCommandError("COM attach requires an explicit verified PID")
            from ansys.aedt.core.internal.clr_module import _clr
            if _clr is None:
                raise BackendCommandError("COM attach requires ansys-pythonnet; install it or use a verified gRPC port")
            _clr.AddReference("Ansys.Ansoft.CoreCOMScripting")
            com = __import__("Ansys.Ansoft.CoreCOMScripting")
            desktop.COMUtil = com.Ansoft.CoreCOMScripting.Util.COMUtil
            return None
        if (validated is None or validated[0] is not desktop or validated[1] != desktop.port
                or getattr(desktop, "machine", None) not in (None, "", "localhost", "127.0.0.1", "::1")):
            raise BackendCommandError("PyAEDT skipped or changed the validated local attach target")
        validated = None
        return old["_Desktop__initialize"](desktop, new_desktop_required=False)

    with _ATTACH_LOCK:
        old = {name: getattr(cls, name) for name in names}
        old_launch = module.launch_aedt
        settings = module.settings
        if borrowed:
            previous_focus = settings.activate_on_init, settings.restore_window_on_init
        try:
            module.launch_aedt = refuse_launch
            if borrowed:
                settings.activate_on_init = settings.restore_window_on_init = False
                if settings.activate_on_init is not False or settings.restore_window_on_init is not False:
                    raise BackendCommandError("Cannot preserve the selected AEDT window's focus")
            if reuse_only is not None:
                cls._check_if_initialized = require_cached_desktop
            cls._validate_port = validate_port
            cls.check_starting_mode = check_starting_mode
            cls._Desktop__initialize = initialize
            cls._Desktop__dispatch_win32 = refuse_launch
            cls._Desktop__run_student = refuse_launch
            yield
        finally:
            module.launch_aedt = old_launch
            for name, method in old.items():
                setattr(cls, name, method)
            if borrowed:
                settings.activate_on_init, settings.restore_window_on_init = previous_focus


def _default_desktop_factory(*, _adopt_owner=None, **kwargs: Any) -> Any:
    # Environment variables silently override explicit targets in PyAEDT.
    for name in ("PYAEDT_PROCESS_ID", "PYAEDT_DESKTOP_PORT"):
        if os.environ.get(name) not in (None, "", "0"):
            raise BackendCommandError(f"unset {name}; this broker requires its explicit PID/port to remain authoritative")
    for name in ("PYAEDT_DOC_GENERATION", "PYAEDT_NON_GRAPHICAL"):
        if os.environ.get(name, "").lower() in ("true", "1", "t"):
            raise BackendCommandError(f"unset {name} before using the attach-only broker")
    configured_version = os.environ.get("PYAEDT_DESKTOP_VERSION")
    if configured_version and configured_version != kwargs.get("version"):
        raise BackendCommandError("PYAEDT_DESKTOP_VERSION conflicts with the explicit AEDT version")
    with _ATTACH_LOCK:
        expected_pid, expected_started = _existing_target_owner(kwargs)
        if _adopt_owner is not None and _adopt_owner != (expected_pid, expected_started):
            raise BackendCommandError("The selected window no longer owns that port")
        configured_port, actual_non_graphical = _pid_launch_hints(expected_pid)
        expected_port = kwargs.get("port") or configured_port
        if kwargs.get("port") and configured_port is not None and kwargs["port"] != configured_port:
            raise BackendCommandError("requested gRPC port differs from the verified process's launch argument")
        if expected_port is None and kwargs.get("aedt_process_id"):
            raise BackendCommandError(
                "PID %s has no discoverable gRPC port; attach by the verified gRPC port instead "
                "(guard launches always record one)" % expected_pid
            )
        if expected_port is not None and (
            not isinstance(expected_port, int) or expected_port <= 0
        ):
            raise BackendCommandError("gRPC port must be a positive integer")
        # For an explicit PID the port comes from that process's own command line, so the
        # PID->port binding is proven without enumerating sockets (an intentional invariant).
        # Post-attach checks below re-verify the returned PID and port.
        vendor_kwargs = dict(kwargs)
        if expected_port is not None:
            # PyAEDT validates version and PID together. Attaching
            # by the verified gRPC port avoids both failure modes; the PID is still verified above
            # and below, and _attach_only_desktop keeps the session explicit.
            # Let PyAEDT discover the version from the already-running session. Passing the
            # guard's version string as well raises the spurious
            # "version specified ... doesn't correspond to the pid" error on some 2026.1 builds.
            vendor_kwargs.pop("aedt_process_id", None)
            vendor_kwargs.pop("version", None)
            vendor_kwargs["port"] = expected_port
            vendor_kwargs["machine"] = vendor_kwargs.get("machine") or "localhost"
        if configured_port is not None:
            vendor_kwargs["non_graphical"] = actual_non_graphical
        module = _audited_desktop_module()
        with _attach_only_desktop(module, kwargs, verified_owner=(expected_pid, expected_started),
                                  grpc_port_hint=expected_port, borrowed=_adopt_owner is not None):
            desktop = module.Desktop(**vendor_kwargs)
        if getattr(desktop, "aedt_process_id", None) != expected_pid:
            raise BackendCommandError("PyAEDT returned a different AEDT PID; no project operation was performed")
        if expected_port is not None and getattr(desktop, "port", None) != expected_port:
            raise BackendCommandError("PyAEDT returned a different AEDT port; no project operation was performed")
        if kwargs.get("version") and str(getattr(desktop, "aedt_version_id", "")) != kwargs["version"]:
            raise BackendCommandError("PyAEDT returned a different AEDT version; no project operation was performed")
        actual_pid, actual_started = _existing_target_owner({"new_desktop": False, "aedt_process_id": expected_pid})
        if (actual_pid, actual_started) != (expected_pid, expected_started):
            raise BackendCommandError("AEDT process identity changed during attach; no project operation was performed")
        desktop._guard_attach_identity = (expected_pid, expected_started, expected_port)
        desktop._guard_borrowed = _adopt_owner is not None
        return desktop


def _call_on_verified_desktop(
    desktop: Any, factory: Callable[..., Any], /, *, creating: bool = False, **kwargs: Any
) -> Any:
    """Run a real app constructor or resolver on the already verified broker object."""
    identity = getattr(desktop, "_guard_attach_identity", None)
    if not identity:
        raise BackendCommandError("Application construction requires a verified Desktop")
    pid, started, port = identity
    if (not port or kwargs.get("new_desktop", False) is not False
            or kwargs.get("aedt_process_id", pid) != pid or kwargs.get("port", port) != port
            or kwargs.get("machine") not in (None, "", "localhost", "127.0.0.1", "::1")):
        raise BackendCommandError("Application target differs from the verified local Desktop")
    module = _audited_desktop_module()

    def check_identity():
        if (module._desktop_sessions.get(pid) is not desktop or len(module._desktop_sessions) != 1
                or desktop.aedt_process_id != pid or desktop.port != port
                or _existing_target_owner({"new_desktop": False, "aedt_process_id": pid}) != (pid, started)
                or desktop.odesktop.GetProcessID() != pid):
            raise BackendCommandError("The verified Desktop or its process identity changed")

    with _attach_only_desktop(module, {"port": port}, verified_owner=(pid, started),
                              grpc_port_hint=port, reuse_only=desktop,
                              borrowed=desktop._guard_borrowed and not creating):
        check_identity()
        app = factory(**kwargs)
        check_identity()
        if app is not None and getattr(app, "desktop_class", None) is not desktop:
            raise BackendCommandError("Application does not belong to the verified Desktop")
        return app


def _default_hfss_factory(desktop: Any, *, creating: bool = False, **kwargs: Any) -> Any:
    """Reuse the already attached Desktop without a second discovery or connection."""
    from ansys.aedt.core import Hfss

    kwargs.pop("version", None)
    return _call_on_verified_desktop(desktop, Hfss, creating=creating, **kwargs)


def _assert_app_on_verified_desktop(app: Any, desktop: Any) -> None:
    """Fail closed when a vendor app object escaped the verified AEDT session."""
    expected_pid = getattr(desktop, "aedt_process_id", None)
    expected_port = getattr(desktop, "port", None)
    session = getattr(app, "desktop_class", None)
    if session is None:
        # Fake/test app objects do not expose a desktop session; a real PyAEDT app does.
        return
    actual_pid = getattr(session, "aedt_process_id", None)
    actual_port = getattr(session, "port", None)
    if isinstance(expected_pid, int) and expected_pid > 0:
        if not isinstance(actual_pid, int) or actual_pid != expected_pid:
            raise BackendCommandError(
                "PyAEDT app object does not belong to the verified AEDT session "
                "(expected PID %s, app PID %r); a vendor fallback launch may have occurred"
                % (expected_pid, actual_pid)
            )
    if isinstance(expected_port, int) and expected_port > 0:
        if isinstance(actual_port, int) and actual_port > 0 and actual_port != expected_port:
            raise BackendCommandError(
                "PyAEDT app object is bound to a different gRPC port (expected %s, app %s)"
                % (expected_port, actual_port)
            )


def _default_wr90_builder(app: Any, output_dir: str, solve: bool) -> dict[str, Any]:
    from wr90_case import build_wr90_case

    return build_wr90_case(app, output_dir, solve)


def _target_dict(target: AedtTarget) -> dict[str, Any]:
    return {"kind": target.kind, "value": target.value}


def _required_text(arguments: Mapping[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise BackendCommandError(f"{name} must be a non-empty string")
    return value.strip()


def _optional_text(arguments: Mapping[str, Any], name: str, default: str = "") -> str:
    value = arguments.get(name, default)
    if not isinstance(value, str):
        raise BackendCommandError(f"{name} must be a string")
    return value.strip()


def _read_value(obj: Any, name: str, *args: Any) -> Any:
    value = getattr(obj, name)
    return value(*args) if callable(value) else value


def _object_name(obj: Any) -> str | None:
    if obj is None:
        return None
    get_name = getattr(obj, "GetName", None)
    if callable(get_name):
        return str(get_name())
    name = getattr(obj, "name", None)
    return str(name) if name is not None else None


def _release(handle: Any) -> bool:
    desktop = getattr(handle, "desktop_class", handle)
    return bool(desktop.release_desktop(close_projects=False, close_on_exit=False))


def _active_design(desktop: Any, project: Any) -> Any:
    if project is None:
        return None
    project_name = _object_name(project)
    try:
        designs = list(_read_value(desktop, "design_list", project_name))
    except AttributeError:
        designs = None
    if designs == []:
        return None
    return desktop.active_design(project)


class PyAedtBackend:
    def __init__(
        self,
        *,
        desktop_factory: Callable[..., Any] | None = None,
        hfss_factory: Callable[..., Any] | None = None,
        wr90_builder: Callable[[Any, str, bool], dict[str, Any]] | None = None,
        official_capabilities: OfficialCapabilities | None = None,
        version: str | None = None,
    ) -> None:
        # Enforcement only applies to the real PyAEDT client; tests inject a fake factory.
        self._real_aedt = desktop_factory is None
        self._desktop_factory = desktop_factory or _default_desktop_factory
        self._hfss_factory = hfss_factory
        self._wr90_builder = wr90_builder or _default_wr90_builder
        self._official = official_capabilities or OfficialCapabilities()
        self._maxwell = MaxwellCapabilities(app_resolver=self._official._resolve_app)
        self._version = version or os.environ.get("AEDT_VERSION", "2026.1")
        self._desktop: Any = None
        self._bound_target: AedtTarget | None = None
        self._adopted = None
        self._borrowed_native = None
        self._apps: dict[tuple[str, str, str | None], Any] = {}
        self._project_paths: dict[str, str] = {}
        self._lock = threading.RLock()

    def execute(
        self,
        target: AedtTarget,
        command: str,
        arguments: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._real_aedt:
                try:
                    result = self._existing_window(target, command, arguments or {})
                except ValueError as exc:
                    raise BackendCommandError(str(exc)) from exc
                if result is not None:
                    return result
            return self._execute(target, command, arguments)

    def _existing_window(self, target, command, arguments):
        from aedt_guard import adoption

        adopting = command == "adopt_aedt_session"
        # A different client may have revoked the grant. Dropping this
        # broker's own handle must still work without reconnecting to AEDT.
        if self._adopted is not None and not self._target_matches(target):
            raise ValueError("This broker is bound to another AEDT window")
        if command == "disconnect_from_aedt" and self._adopted is not None:
            return self._disconnect_borrowed(arguments)
        if adopting and self._adopted is not None:
            record = adoption.active(target)
            if self._adopted != record:
                self.release()
        else:
            record = adoption.active(target, previous=self._adopted)
        if adopting:
            if target.kind != "pid":
                raise ValueError("Select the window by its PID")
            if record and (arguments.get("expected_create_time") != record["create_time"]
                           or arguments.get("grpc_port") not in (None, record["port"])):
                raise ValueError("The selected process or port has changed. Refresh guard_status")
        if record or adopting:
            if command == "disconnect_from_aedt":
                return self._disconnect_borrowed(arguments)
            if self._adopted is None:
                if self._desktop is not None:
                    raise ValueError("This broker is already connected. Do not adopt a managed launch")
                record, desktop, native, busy = adoption.open_window(
                    target, arguments, self._version, record, self._desktop_factory)
                self._adopted, self._desktop, self._borrowed_native = record, desktop, native
                self._bound_target = AedtTarget("pid", record["pid"])
                if adopting:
                    return {**adoption.status(record, busy), "connected": True, "aedt_version": self._version}
            return adoption.dispatch(self._adopted, self._borrowed_native, target, command, arguments)
        if command == "read_existing_report":
            from aedt_guard.existing_desktop import read_existing
            desktop = self._desktop_for(target)
            return read_existing(desktop.odesktop, pid=desktop.aedt_process_id, port=desktop.port,
                                 version=desktop.aedt_version_id, target=target, command=command,
                                 arguments=arguments)
        return None

    def _disconnect_borrowed(self, arguments):
        if arguments.get("close_desktop") or arguments.get("close_projects"):
            raise ValueError("The user owns this window. Disconnect without closing it or its projects")
        return {"disconnected": self._adopted is not None and self.release(),
                "closed_desktop": False, "closed_projects": False, "forced_termination": False}

    def _execute(
        self,
        target: AedtTarget,
        command: str,
        arguments: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if command not in _DESKTOP_COMMANDS | _HFSS_COMMANDS:
            raise BackendCommandError(f"unsupported command: {command}")
        if command in {"run_python_code", "run_python_script"} and self._real_aedt:
            allowed = os.environ.get("AEDT_MCP_ALLOW_ARBITRARY_CODE", "").strip().lower() in {
                "1", "true", "yes", "on"
            }
            if not allowed:
                raise BackendCommandError(
                    "E_ARBITRARY_CODE_DISABLED: arbitrary broker code is disabled by default; "
                    "use dedicated tools; a human operator can enable this for a supervised session"
                )
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            raise BackendCommandError("arguments must be an object")

        if command in MAXWELL_COMMANDS:
            desktop = self._desktop_for(target)
            try:
                return self._maxwell.execute(
                    command, desktop=desktop, target=target, arguments=arguments,
                )
            except CapabilityError as exc:
                raise BackendCommandError(str(exc)) from exc
        if command in OFFICIAL_BACKEND_COMMANDS:
            desktop = self._desktop_for(target)
            # Preserve the requested path for export identity verification.
            if command != "export_results":
                arguments = self._normalize_arguments(
                    desktop, arguments, prefer_name=command != "create_design"
                )
            try:
                result = self._official.execute(
                    command,
                    desktop=desktop,
                    target=target,
                    arguments=arguments,
                    connection_kwargs=self._connection_kwargs(
                        self._bound_target or target
                    ),
                )
            except BuilderPreflightError as exc:
                raise BackendCommandError(str(exc), code="builder_project_preflight") from exc
            except CapabilityError as exc:
                raise BackendCommandError(str(exc)) from exc
            if command == "open_project" and isinstance(result, Mapping):
                opened_path = result.get("project_path")
                if isinstance(opened_path, str) and opened_path.lower().endswith((".aedt", ".aedb")):
                    self._project_paths[Path(opened_path).stem.lower()] = opened_path
            if command == "close_projects":
                self._project_paths.clear()
            if command == "disconnect_from_aedt":
                self._apps.clear()
                self._desktop = None
                self._bound_target = None
                self._project_paths.clear()
            return result
        if command in _DESKTOP_COMMANDS:
            result = self._execute_desktop(target, command, arguments)
            if command == "close_projects":
                self._official.clear_local_state()
            return result
        return self._execute_hfss(target, command, arguments)

    def release(self) -> bool:
        with self._lock:
            borrowed = self._adopted is not None
            self._adopted = self._borrowed_native = None
            self._bound_target = None
            self._project_paths.clear()
            if self._desktop is None:
                return borrowed
            desktop = self._desktop
            self._apps.clear()
            self._official.clear_local_state()
            self._desktop = None
            self._bound_target = None
            return _release(desktop)

    @property
    def session_pid(self) -> int | None:
        with self._lock:
            if self._desktop is None or self._adopted is not None:
                return None
            pid = getattr(self._desktop, "aedt_process_id", None)
            return pid if type(pid) is int and pid > 0 else None

    def close_for_user_request(self) -> bool:
        with self._lock:
            if self._adopted is not None:
                return self.release()
            if self._desktop is None:
                return False
            desktop = self._desktop
            self._apps.clear()
            self._official.clear_local_state()
            self._desktop = None
            self._bound_target = None
            desktop.odesktop.QuitApplication()
            return True

    def _desktop_for(self, target: AedtTarget) -> Any:
        if self._desktop is None:
            if self._real_aedt:
                from aedt_guard import managed

                managed.enforce_target(target)
            self._desktop = self._desktop_factory(**self._connection_kwargs(target))
            self._bound_target = target
            return self._desktop

        if not self._target_matches(target):
            raise BackendCommandError(
                f"broker is bound to {self._bound_target.key}; requested {target.key}"
            )
        return self._desktop

    @staticmethod
    def _desktop_project_file(desktop: Any) -> str | None:
        # PyAEDT 1.12: project_file is not a Desktop attribute; use active_project_name plus
        # project_path(name). Keep project_file as a fallback for fakes/older builds.
        name = getattr(desktop, "active_project_name", None)
        if callable(name):
            name = name()
        if isinstance(name, str) and name:
            getter = getattr(desktop, "project_path", None)
            if callable(getter):
                try:
                    value = getter(name)
                except TypeError:
                    value = getter()
                if isinstance(value, (str, Path)) and str(value).lower().endswith((".aedt", ".aedb")):
                    return str(value)
        value = getattr(desktop, "project_file", None)
        if isinstance(value, (str, Path)) and str(value).lower().endswith((".aedt", ".aedb")):
            return str(value)
        return None

    def _resolve_project_argument(self, desktop: Any, value: Any, *, prefer_name: bool = False) -> Any:
        """Map a bare/relative project name to what the next consumer needs.

        - ``prefer_name=True`` (get_pyaedt_app / desktop handlers): return the open project's
          *name*; PyAEDT's app resolver rejects an absolute path with
          "project ... doesn't exist in current desktop".
        - default (app factory / project guard): return the absolute path of the open project,
          because the project guard refuses bare names it cannot find in its search roots.
        """
        if value is None or value == "":
            return value
        text = str(value)
        lowered = text.lower()
        if lowered.endswith((".aedt", ".aedb")) or "/" in text or "\\" in text:
            path = Path(text).expanduser()
            if path.is_file() or (path.suffix.lower() == ".aedb" and path.is_dir()):
                resolved = str(path.resolve())
                return path.stem if prefer_name else resolved
            return text
        key = text.lower()
        if key in self._project_paths:
            return Path(self._project_paths[key]).stem if prefer_name else self._project_paths[key]
        active = getattr(desktop, "active_project_name", None)
        if callable(active):
            active = active()
        if not isinstance(active, str) or not active:
            legacy = getattr(desktop, "active_project", None)
            legacy = legacy() if callable(legacy) else legacy
            if isinstance(legacy, str):
                active = legacy
        project_file = self._desktop_project_file(desktop)
        if isinstance(active, str) and active.lower() == key and project_file:
            self._project_paths[key] = project_file
            return Path(project_file).stem if prefer_name else project_file
        if project_file and Path(project_file).stem.lower() == key:
            self._project_paths[key] = project_file
            return Path(project_file).stem if prefer_name else project_file
        return text

    def _normalize_arguments(
        self, desktop: Any, arguments: Mapping[str, Any] | None, *, prefer_name: bool = False
    ) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            return {}
        normalized = dict(arguments)
        if "project_name" in normalized:
            normalized["project_name"] = self._resolve_project_argument(
                desktop, normalized.get("project_name"), prefer_name=prefer_name
            )
        return normalized

    def _target_matches(self, target: AedtTarget) -> bool:
        if target == self._bound_target:
            return True
        if target.kind == "pid":
            return getattr(self._desktop, "aedt_process_id", None) == target.value
        return getattr(self._desktop, "port", None) == target.value

    def _connection_kwargs(self, target: AedtTarget) -> dict[str, Any]:
        # Attach-only: the running desktop is already verified, and PyAEDT's
        # `version`+PID validation raises a spurious
        # "version ... doesn't correspond to the pid" error on some AEDT builds.
        # Let PyAEDT discover the version from the targeted session instead.
        kwargs: dict[str, Any] = {
            "version": self._version,
            "non_graphical": False,
            "new_desktop": False,
            "close_on_exit": False,
        }
        port: int | None = None
        if target.kind == "pid":
            desktop = self._desktop
            if (
                desktop is not None
                and getattr(desktop, "aedt_process_id", None) == target.value
                and isinstance(getattr(desktop, "port", None), int)
            ):
                port = int(desktop.port)
            if port is not None:
                kwargs.update({"machine": "localhost", "port": port})
            else:
                kwargs["aedt_process_id"] = target.value
        else:
            kwargs.update({"machine": "localhost", "port": target.value})
        return kwargs

    def _execute_desktop(
        self,
        target: AedtTarget,
        command: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        desktop = self._desktop_for(target)
        if command == "ping":
            return self._ping(desktop, target)
        if command == "project_info":
            return self._project_info(desktop, target)
        if command == "close_projects":
            return self._close_projects(desktop, target, arguments)
        return self._save_project(desktop, target, arguments)

    def _execute_hfss(
        self,
        target: AedtTarget,
        command: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        if command == "analysis_status" and arguments.get("desktop_only") is True:
            from aedt_guard.adoption import solver_running
            desktop = self._desktop_for(target)
            running = solver_running(desktop.odesktop)
            if running is None:
                raise BackendCommandError("Cannot verify native desktop solver activity")
            return {"running": running}
        if command in ("export_saved_fields", "export_saved_results"):
            return self._export_snapshot(target, arguments, fields_only=command == "export_saved_fields")
        if command == "build_wr90_waveguide":
            project_name = _optional_text(
                arguments, "project_name", "Classic_WR90_Waveguide"
            )
            design_name = _optional_text(arguments, "design_name", "WR90_TE10")
            output_dir = _required_text(arguments, "output_dir")
            solve = arguments.get("solve", True)
            if not isinstance(solve, bool):
                raise BackendCommandError("solve must be a boolean")
            if solve:
                from aedt_guard.audit import enforce_analyze as _enforce_analyze

                _verdict = _enforce_analyze(
                    "build_wr90_waveguide", arguments,
                    project=project_name, design=design_name, setup=None,
                )
                if not _verdict["allowed"]:
                    raise BackendCommandError("E_UNGUARDED_ANALYZE: " + _verdict["reason"])
        else:
            project_name = _required_text(arguments, "project_name")
            design_name = _required_text(arguments, "design_name")
        raw_project_name = project_name
        self._desktop_for(target)
        borrowed_image = self._adopted is not None and command == "export_report_image"
        if borrowed_image:
            from aedt_guard.existing_desktop import active_hfss_path

            # Desktop.project_path / design_list can change the operator's active project.
            try:
                project_name = active_hfss_path(self._borrowed_native, project_name, design_name)
            except Exception as exc:
                raise BackendCommandError(f"Cannot verify the active HFSS design: {exc}") from exc
        else:
            project_name = self._resolve_project_argument(self._desktop, project_name)
        if self._real_aedt and not borrowed_image and (
            command == "export_report_image" or
            (command == "export_farfield_report" and arguments.get("read_solution_data"))
        ):
            # Hfss(project=..., design=...) can silently insert a missing design.
            # Only construct the client after verifying a pre-existing, open design.
            name = Path(project_name).stem if str(project_name).lower().endswith(".aedt") else project_name
            if (name not in self._desktop.project_list or design_name not in self._desktop.design_list(name)
                    or self._desktop.design_type(name, design_name) != "HFSS"):
                raise BackendCommandError("Select an open HFSS design or use export_saved_results for an archive")
            actual_path = (Path(self._desktop.project_path(name)) / (name + ".aedt")).resolve(strict=True)
            if Path(project_name).is_absolute() and Path(project_name).resolve(strict=True) != actual_path:
                raise BackendCommandError("Open project does not match the selected export path")
            project_name = str(actual_path)
        kwargs = self._connection_kwargs(self._bound_target or target)
        kwargs.update({"project": project_name, "design": design_name})

        if command in {"create_hfss_design", "build_wr90_waveguide"}:
            requested = _optional_text(arguments, "solution_type", "DrivenModal")
            try:
                kwargs["solution_type"] = _SOLUTION_TYPES[requested]
            except KeyError as exc:
                raise BackendCommandError(
                    f"unsupported HFSS solution_type: {requested}"
                ) from exc
        elif command == "start_analysis":
            kwargs["setup"] = _required_text(arguments, "setup_name")
            from aedt_guard.audit import enforce_analyze as _enforce_analyze

            _verdict = _enforce_analyze(
                "start_analysis",
                arguments,
                project=raw_project_name,
                design=design_name,
                setup=kwargs["setup"],
            )
            if not _verdict["allowed"]:
                raise BackendCommandError("E_UNGUARDED_ANALYZE: " + _verdict["reason"])

        app_key = (project_name, design_name, kwargs.get("solution_type"))
        app = self._apps.get(app_key)
        if app is None:
            if self._hfss_factory is None:
                app = _default_hfss_factory(self._desktop, creating=command in {
                    "create_hfss_design", "build_wr90_waveguide",
                }, **kwargs)
            else:
                app = self._hfss_factory(**kwargs)
            _assert_app_on_verified_desktop(app, self._desktop)
            self._apps[app_key] = app
        if command == "build_wr90_waveguide":
            result = self._wr90_builder(app, output_dir, solve)
            return {"target": _target_dict(target), **result}
        if command == "create_hfss_design":
            return {
                "target": _target_dict(target),
                "project_name": str(getattr(app, "project_name", project_name)),
                "design_name": str(getattr(app, "design_name", design_name)),
                "solution_type": str(
                    getattr(app, "solution_type", kwargs["solution_type"])
                ),
            }
        if command == "start_analysis":
            blocking = arguments.get("blocking", False)
            if not isinstance(blocking, bool):
                raise BackendCommandError("blocking must be a boolean")
            setup_name = kwargs["setup"]
            # PyAEDT 1.12 calls Analyze(name) on 2023 R1. Only ordinary
            # HFSS setups use that blocking API, Optimetrics has its own path.
            native_blocking = (
                getattr(self._desktop, "aedt_version_id", None) == "2023.1"
                and getattr(app, "design_type", None) == "HFSS"
                and setup_name in app.get_setups()
            )
            settings = {}
            if arguments.get("num_cores") is not None:
                cores = arguments["num_cores"]
                if type(cores) is not int or cores < 1:
                    raise BackendCommandError("num_cores must be a positive integer")
                settings = {"cores": cores, "tasks": 1, "use_auto_settings": False}
            if arguments.get("_resource_ticket"):
                from aedt_guard.intervention import arm
                arm(arguments["_resource_ticket"], self._desktop, project_name, design_name, setup_name)
            started = bool(app.analyze_setup(name=setup_name, blocking=blocking or native_blocking, **settings))
            return {
                "target": _target_dict(target),
                "project_name": project_name,
                "design_name": design_name,
                "setup_name": setup_name,
                "blocking": blocking,
                "native_blocking": native_blocking,
                "started": started,
                "solver_completion_confirmed": False,
                "convergence_confirmed": False,
                "completion_evidence_required": "Inspect the native profile and convergence for this exact submission; API success is not completion.",
            }

        # --- v1.5 guarded-workflow extensions (additive; no change to old commands) ---
        if command == "abort_analysis":
            stop = getattr(app, "stop_simulations", None)
            if not callable(stop):
                raise BackendCommandError(
                    "abort_analysis is unsupported by this PyAEDT build (no stop_simulations)"
                )
            detail = stop(clean_stop=True)
            return {
                "target": _target_dict(target),
                "project_name": project_name,
                "design_name": design_name,
                "stopped": True,
                "detail": str(detail)[:200],
            }
        if command == "preflight_design":
            return self._preflight_design(app, target, arguments)
        if command == "finalize_solve":
            return self._finalize_solve(app, target, arguments)
        if command == "export_farfield_report":
            if arguments.get("read_solution_data") is True:
                from aedt_guard.solution_cuts import export_solution_cuts

                out = Path(_required_text(arguments, "output_dir")).expanduser().resolve()
                out.mkdir(parents=True, exist_ok=True)
                options = {k: arguments[k] for k in (
                    "setup_name", "sweep_name", "cuts", "frequencies_ghz", "include_directivity",
                    "realized_gain_run_id", "realized_gain_sphere",
                ) if k in arguments}
                values = export_solution_cuts(app, output_dir=out, **options)
                return {"target": _target_dict(target), "output_dir": str(out), "non_empty": True,
                        "setup_name": options["setup_name"], "frequencies_ghz": options.get("frequencies_ghz"),
                        **values}
            return self._export_farfield_report(app, target, arguments)
        if command == "export_report_image":
            return self._export_report_image(app, target, arguments)
        if command == "set_infinite_sphere":
            return self._set_infinite_sphere(app, target, arguments)

        activity = _read_value(app, "are_there_simulations_running")
        if type(activity) not in (int, float, bool) or not math.isfinite(activity) or activity < 0:
            raise BackendCommandError("Cannot verify native desktop solver activity")
        running = bool(activity)
        setups = list(app.get_setups())
        return {
            "target": _target_dict(target),
            "project_name": project_name,
            "design_name": design_name,
            "running": running,
            "setups": [str(item) for item in setups],
            "solver_completion_confirmed": False,
            "convergence_confirmed": False,
            "activity_scope": "desktop",
            "completion_evidence_required": "Idle state and existing results do not establish completion of the latest solve.",
        }

    # ------------------------------------------------------------------
    # v1.5 guarded-workflow helpers (new commands only; additive)
    # ------------------------------------------------------------------

    @staticmethod
    def _probe_solution_data(app: Any, setup_name: str) -> bool | None:
        """True/False/None: does the named setup have solution data?

        None means the probe itself was inconclusive (attribute/API missing or
        an unexpected vendor error such as KeyError('HFSS Terminal Network')).
        """
        try:
            known: list[bool] = []
            for setup in getattr(app, "setups", None) or []:
                if str(getattr(setup, "name", "")) != str(setup_name):
                    continue
                solved = getattr(setup, "is_solved", None)
                if solved is not None:
                    known.append(bool(solved))
            if known:
                return any(known)
        except Exception:
            # vendor internals can raise for Terminal/mixed solution types
            return None
        # Do NOT fall back to a report/solution-data query here: on designs whose sweeps the app
        # created, PyAEDT's report plumbing prints repeated AEDT script-macro errors ("Solution is
        # not a property name") into the user's message window, once per job, before the solve, and
        # the answer only restates what the setup already exposes. "Could not determine" is honest.
        return None

    def _preflight_design(
        self,
        app: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        reports_cleared = _clear_design_reports(app)
        attempts = arguments.get("validate_attempts", 3)
        try:
            attempts = max(1, int(attempts))
        except (TypeError, ValueError):
            raise BackendCommandError("validate_attempts must be a positive integer")
        setup_name = _optional_text(arguments, "setup_name") or None
        require_ff_sphere = bool(arguments.get("require_ff_sphere", True))

        validation_passed = False
        last_error: str | None = None
        validate = getattr(app, "validate_simple", None)
        for _ in range(attempts):
            try:
                if callable(validate) and bool(validate()):
                    validation_passed = True
                    break
            except Exception as exc:  # noqa: BLE001 - report, then retry
                last_error = repr(exc)[:200]
            time.sleep(2.0)

        ff_sphere_present: bool | None = None
        try:
            field_setups = getattr(app, "field_setup_names", None)
            if isinstance(field_setups, (list, tuple)):
                ff_sphere_present = bool(len(field_setups))
        except Exception:
            ff_sphere_present = None

        solution_data_present: bool | None = None
        if setup_name:
            solution_data_present = self._probe_solution_data(app, setup_name)

        if require_ff_sphere and ff_sphere_present is False:
            raise BackendCommandError(
                "preflight_design refused submission: no infinite-sphere/radiation "
                "setup found (E_FF_SPHERE_MISSING). Insert an infinite sphere before "
                "solving if far fields are required, or set require_ff_sphere=false. "
                "Note: an infinite sphere also requires an existing radiation "
                "boundary (open region); AEDT refuses the sphere insertion without one."
            )
        if not validation_passed:
            raise BackendCommandError(
                "preflight_design refused submission: geometry validation failed "
                "after %d attempt(s) (E_VALIDATE_FALSE): %s"
                % (attempts, last_error or "unknown reason")
            )
        return {
            "target": _target_dict(target),
            "validation_passed": validation_passed,
            "validation_attempts": attempts,
            "ff_sphere_present": ff_sphere_present,
            "ff_sphere_required": require_ff_sphere,
            "solution_data_present_before_submit": solution_data_present,
            "reports_cleared": reports_cleared,
            "last_error": last_error,
            "note": "preflight passed; evidence fields None mean 'could not determine'.",
        }

    def _finalize_solve(
        self,
        app: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        setups_arg = arguments.get("setups")
        if setups_arg is None:
            try:
                setups = [str(getattr(s, "name", "")) for s in (getattr(app, "setups", None) or [])]
            except Exception as exc:  # vendor internals can raise for mixed solution types
                raise BackendCommandError(
                    "finalize_solve could not enumerate setups (%s); pass setups=[...] explicitly"
                    % repr(exc)[:120]
                ) from exc
        elif isinstance(setups_arg, str):
            setups = [setups_arg]
        elif isinstance(setups_arg, (list, tuple)):
            setups = [str(item) for item in setups_arg]
        else:
            raise BackendCommandError("setups must be a name, a list of names, or omitted")
        if not setups:
            raise BackendCommandError("finalize_solve requires at least one setup")

        try:
            saved = bool(app.save_project())
        except Exception as exc:  # noqa: BLE001
            raise BackendCommandError("finalize failed: save_project raised (E_SAVE_MISSING): %s" % exc) from exc
        if not saved:
            raise BackendCommandError("finalize failed: save_project returned False (E_SAVE_MISSING)")

        probe = {name: self._probe_solution_data(app, name) for name in setups}
        missing = [name for name, ok in probe.items() if ok is False]
        unknown = [name for name, ok in probe.items() if ok is None]
        return {
            "target": _target_dict(target),
            "saved": True,
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
            "setup_solution_data": probe,
            "incomplete_setups": missing,
            "unverified_setups": unknown,
            "solution_data_complete": False if missing else None if unknown else True,
            "note": "True = solution data present for that setup; None = could not determine. "
                    "Incomplete setups mean the run must not be reported as COMPLETED.",
        }

    def _export_farfield_report(
        self,
        app: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        setup_name = _required_text(arguments, "setup_name")
        out_dir = _required_text(arguments, "output_dir")
        post = getattr(app, "post", None)
        if post is None:
            raise BackendCommandError("far-field export unavailable for this design (E_API_MISUSE)")
        presets = {
            "theta_phi0": ({"Phi": ["0deg"]}, "Theta"),
            "theta_phi90": ({"Phi": ["90deg"]}, "Theta"),
            "phi_theta90": ({"Phi": ["All"], "Theta": ["90deg"]}, "Phi"),
            # a full theta/phi grid: every phi is a family member, so the export holds one
            # column per phi and the directivity integral has the whole sphere to work with
            "sphere_grid": ({"Phi": ["All"]}, "Theta"),
        }
        cuts = arguments.get("cuts") or ["theta_phi0", "phi_theta90"]
        if isinstance(cuts, str):
            cuts = [cuts]
        unknown = [str(c) for c in cuts if str(c) not in presets]
        if unknown:
            raise BackendCommandError("unknown cuts %s; choose from %s" % (unknown, sorted(presets)))
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        sweep_name = _optional_text(arguments, "sweep_name") or None
        raw_frequencies = arguments.get("frequencies_ghz")
        if raw_frequencies is None:
            frequencies: list[float | None] = [None]
        elif isinstance(raw_frequencies, (int, float)):
            frequencies = [float(raw_frequencies)]
        else:
            frequencies = [float(f) for f in raw_frequencies]
        if not frequencies or any(f is not None and not 0 < f < float("inf") for f in frequencies):
            raise BackendCommandError("Supply finite positive frequencies in GHz")
        if len(set(frequencies)) != len(frequencies):
            raise BackendCommandError("Duplicate far-field frequency")
        results: dict[str, Any] = {}
        unavailable: list[float] = []
        for frequency in frequencies:
            at_frequency: list[bool] = []
            for cut in cuts:
                variations, sweep = presets[str(cut)]
                if frequency is None:
                    setup_sweep = "%s : %s" % (setup_name, sweep_name or "LastAdaptive")
                    variant = variations
                    suffix = ""
                else:
                    setup_sweep = (
                        "%s : %s" % (setup_name, sweep_name)
                        if sweep_name
                        else "%s : LastAdaptive" % setup_name
                    )
                    label = str(frequency).removesuffix(".0") + "GHz"
                    variant = {**variations, "Freq": [label]}
                    suffix = "@" + label
                rep = False
                for _attempt in range(3):
                    # gain only by default: the directivity expression made real solves stall
                    # in the sweep phase (eight idle hf3d workers for thirty minutes), so it is
                    # opt-in per task rather than always on
                    expressions = ["dB(GainTotal)"]
                    if arguments.get("include_directivity") is True:
                        expressions.append("dB(DirectivityTotal)")
                    rep = post.create_report(
                        expressions=expressions,
                        setup_sweep_name=setup_sweep,
                        primary_sweep_variable=sweep,
                        report_category="Far Fields",
                        variations=variant,
                        plot_type="Rectangular Plot",
                    )
                    if rep:
                        break
                    # create_report returns False while the design's solution
                    # context is still settling right after a solve
                    time.sleep(2.0)
                if not rep:
                    raise BackendCommandError(
                        "create_report returned False for setup=%r sweep=%r freq=%r "
                        "after 3 attempts (far-field data may be unavailable for that "
                        "solution)" % (setup_name, setup_sweep, frequency)
                    )
                report_name = _resolve_report_name(rep)
                try:
                    exported = Path(post.export_report_to_csv(out_dir, report_name))
                finally:
                    _drop_report(post, report_name)
                rows = 0
                if exported.is_file():
                    try:
                        with exported.open(encoding="utf-8") as handle:
                            rows = sum(1 for _ in handle)
                    except Exception:
                        rows = 0
                entry = {
                    "report_name": report_name,
                    "path": str(exported),
                    "exists": exported.is_file(),
                    "rows": rows,
                    "non_empty": rows > 1,
                    "frequency_ghz": frequency,
                }
                if "dB(DirectivityTotal)" in expressions:
                    # export_report_to_csv writes only the primary trace, so the directivity
                    # needs its own report and its own file next to the gain one
                    direct = False
                    direct_error = None
                    try:
                        for _attempt in range(3):
                            direct = post.create_report(
                                expressions=["dB(DirectivityTotal)"],
                                setup_sweep_name=setup_sweep,
                                primary_sweep_variable=sweep,
                                report_category="Far Fields",
                                variations=variant,
                                plot_type="Rectangular Plot",
                            )
                            if direct:
                                break
                            time.sleep(2.0)
                    except Exception as exc:  # noqa: BLE001 - the metric is optional
                        # AEDT rejects dB(DirectivityTotal) for some designs, and the failed
                        # command poisons the worker session, so record it and move on instead
                        # of failing the whole run for an optional column
                        direct = False
                        direct_error = "%s: %s" % (type(exc).__name__, str(exc)[:160])
                    if direct_error:
                        entry["directivity_error"] = direct_error
                    if direct:
                        direct_name = _resolve_report_name(direct)
                        try:
                            direct_path = Path(post.export_report_to_csv(out_dir, direct_name))
                        finally:
                            _drop_report(post, direct_name)
                        entry["directivity_path"] = str(direct_path)
                        entry["directivity_rows"] = sum(
                            1 for _ in direct_path.open(encoding="utf-8")) \
                            if direct_path.is_file() else 0
                results["%s%s" % (cut, suffix)] = entry
                at_frequency.append(rows > 1)
            if frequency is not None and not any(at_frequency):
                unavailable.append(float(frequency))
        empty = [k for k, v in results.items() if not v["non_empty"]]
        if unavailable:
            raise BackendCommandError(
                "E_FF_FREQ_UNAVAILABLE: no radiated fields exported at %s GHz. "
                "An HFSS sweep only stores far fields at frequencies where fields "
                "were saved (enable Save Fields on the sweep) or at the adaptive "
                "solution frequency; otherwise limit frequencies_ghz to the "
                "adaptive frequency." % ", ".join("%g" % f for f in unavailable)
            )
        if empty:
            raise BackendCommandError(
                "far-field export produced empty report(s) %s (E_REPORT_EMPTY); "
                "setup %s may lack radiated-field data (infinite sphere must exist at solve time)"
                % (empty, setup_name)
            )
        coverage = {}
        if arguments.get("realized_gain_run_id") is not None:
            from aedt_guard.coverage_export import export_realized_gain_grid

            solution = f"{setup_name} : {sweep_name or 'LastAdaptive'}"
            coverage["realized_gain_grid"] = export_realized_gain_grid(
                app, solution, frequencies, out_dir,
                arguments["realized_gain_run_id"], arguments.get("realized_gain_sphere"))
        return {
            "target": _target_dict(target),
            "setup_name": setup_name,
            "output_dir": out_dir,
            "cuts": results,
            **coverage,
            "frequencies_ghz": [f for f in frequencies if f is not None] or None,
            "non_empty": True,
            "note": "Non-empty CSV proves the report has rows, not that the far field "
                    "belongs to the latest solve; pair with finalize_solve evidence.",
        }


    def _ping(self, desktop: Any, target: AedtTarget) -> dict[str, Any]:
        project = desktop.active_project()
        design = _active_design(desktop, project)
        return {
            "connected": True,
            "target": _target_dict(target),
            "aedt_version": str(getattr(desktop, "aedt_version_id", self._version)),
            "pid": getattr(desktop, "aedt_process_id", None),
            "port": getattr(desktop, "port", None),
            "active_project": _object_name(project),
            "active_design": _object_name(design),
        }

    def _project_info(self, desktop: Any, target: AedtTarget) -> dict[str, Any]:
        projects = list(_read_value(desktop, "project_list"))
        project = desktop.active_project()
        design = _active_design(desktop, project)
        project_name = _object_name(project)
        design_name = _object_name(design)
        design_type = None
        if project_name and design_name:
            design_type = desktop.design_type(project_name, design_name)
        return {
            "target": _target_dict(target),
            "projects": [str(item) for item in projects],
            "active_project": project_name,
            "active_design": design_name,
            "design_type": str(design_type) if design_type is not None else None,
        }

    def _save_project(
        self,
        desktop: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        project = desktop.active_project()
        project_name = _object_name(project)
        if not project_name:
            raise BackendCommandError("AEDT has no active project to save")
        path = _optional_text(arguments, "path")
        saved = bool(desktop.save_project(project_name, path or None))
        return {
            "target": _target_dict(target),
            "project_name": project_name,
            "path": path or None,
            "saved": saved,
        }

    def _set_infinite_sphere(
        self,
        app: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Set only the far-field infinite-sphere sampling ranges.

        This is a fixed, non-code capability for the common "native E-plane 360"
        case. It never changes geometry, materials, ports or excitation. An
        existing sphere is edited in place, so the already-solved fields are
        reused and no FEM re-solve is required; only the far-field sampling
        (post-processing) changes.
        """
        name = _optional_text(arguments, "name") or "InfiniteSphere"
        if any(char in name for char in "\\/:*?\"<>|"):
            raise BackendCommandError("infinite sphere name contains an invalid character")
        try:
            theta_start = float(arguments.get("theta_start", 0.0))
            theta_stop = float(arguments.get("theta_stop", 180.0))
            theta_step = float(arguments.get("theta_step", 10.0))
            phi_start = float(arguments.get("phi_start", 0.0))
            phi_stop = float(arguments.get("phi_stop", 360.0))
            phi_step = float(arguments.get("phi_step", 10.0))
        except (TypeError, ValueError) as exc:
            raise BackendCommandError("infinite-sphere ranges and steps must be numbers") from exc
        if not (-180.0 <= theta_start < theta_stop <= 180.0):
            raise BackendCommandError("theta range must satisfy -180 <= start < stop <= 180")
        if not (0.0 <= phi_start < phi_stop <= 360.0):
            raise BackendCommandError("phi range must satisfy 0 <= start < stop <= 360")
        for label, step in (("theta_step", theta_step), ("phi_step", phi_step)):
            if not (0.5 <= step <= 30.0):
                raise BackendCommandError("%s must be between 0.5 and 30 degrees" % label)
        existing = None
        try:
            for setup in list(getattr(app, "field_setups", []) or []):
                if str(getattr(setup, "name", "")) == name:
                    existing = setup
                    break
        except Exception:  # noqa: BLE001 - fall back to creating a new setup
            existing = None
        if existing is not None:
            # Edit in place. Far-field sampling is post-processing over the already
            # solved fields; deleting/recreating the setup or re-running HFSS would
            # discard/recompute data unnecessarily.
            existing.theta_start = theta_start
            existing.theta_stop = theta_stop
            existing.theta_step = theta_step
            existing.phi_start = phi_start
            existing.phi_stop = phi_stop
            existing.phi_step = phi_step
            return {
                "target": _target_dict(target),
                "project_name": getattr(app, "project_name", None),
                "design_name": getattr(app, "design_name", None),
                "name": name,
                "theta_start": theta_start,
                "theta_stop": theta_stop,
                "theta_step": theta_step,
                "phi_start": phi_start,
                "phi_stop": phi_stop,
                "phi_step": phi_step,
                "field_setup_updated": True,
                "requires_resolve": False,
                "far_field_data_reused": True,
                "geometry_changed": False,
                "note": "Far-field sampling updated in place; no FEM re-solve is required. "
                        "Recreate/open the report to read the new angles.",
            }
        design = getattr(app, "odesign", None)
        if design is None:
            raise BackendCommandError("design object is unavailable")
        sphere = app.insert_infinite_sphere(
            name=name,
            theta_start=theta_start,
            theta_stop=theta_stop,
            theta_step=theta_step,
            phi_start=phi_start,
            phi_stop=phi_stop,
            phi_step=phi_step,
        )
        return {
            "target": _target_dict(target),
            "project_name": getattr(app, "project_name", None),
            "design_name": getattr(app, "design_name", None),
            "name": name,
            "theta_start": theta_start,
            "theta_stop": theta_stop,
            "theta_step": theta_step,
            "phi_start": phi_start,
            "phi_stop": phi_stop,
            "phi_step": phi_step,
            "field_setup_created": bool(sphere),
            "requires_resolve": False,
            "far_field_data_reused": False,
            "geometry_changed": False,
            "note": "New far-field sampling sphere created; no FEM solve is required, "
                    "but the report may need to be recreated for the new angles.",
        }

    def _export_report_image(
        self,
        app: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Export fixed AEDT-native report images (3D/E/H) from solved data.

        This fixed API never executes arbitrary code, rebuilds geometry, solves or saves
        the project. Created reports are temporary unless explicitly kept.
        """
        setup_name = _optional_text(arguments, "setup_name") or "Setup1"
        out_dir = Path(_required_text(arguments, "output_dir")).expanduser()
        borrowed = getattr(self, "_adopted", None) is not None
        if borrowed:
            from aedt_guard.existing_desktop import _destination
            from aedt_guard.saved_fields import _publish

            if not out_dir.exists():
                _destination(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        frequency = _optional_text(arguments, "frequency") or "10GHz"
        if frequency and frequency[0].isdigit() and "ghz" not in frequency.lower():
            frequency = frequency + "GHz"
        if any(c in frequency for c in '\\/:*?"<>|') or not frequency.isprintable():
            raise BackendCommandError("Invalid report frequency label")
        raw_plots = arguments.get("plots") or ["3d", "e", "h"]
        if isinstance(raw_plots, str):
            raw_plots = [part.strip() for part in raw_plots.split(",") if part.strip()]
        plots = {str(item).lower() for item in raw_plots}
        unknown = plots - {"3d", "e", "h"}
        if unknown:
            raise BackendCommandError("unknown plots %s; choose from 3d/e/h" % sorted(unknown))
        try:
            width = int(arguments.get("width") or 1600)
            height = int(arguments.get("height") or 1200)
        except (TypeError, ValueError) as exc:
            raise BackendCommandError("width/height must be integers") from exc
        if not (100 <= width <= 8000 and 100 <= height <= 8000):
            raise BackendCommandError("width/height must be between 100 and 8000")
        post = getattr(app, "post", None)
        if post is None:
            raise BackendCommandError("report-image export unavailable (no post processor)")
        raw_specs = arguments.get("report_specs")
        keep_report = bool(arguments.get("keep_report", False))

        def _create_image_report(kwargs):
            # A user-owned design may already contain plots called "PE_10", etc.
            # Never style, paste into or delete one of these, even if AEDT aliases a name.
            existing = set()
            if borrowed:
                names = app.odesign.GetModule("ReportSetup").GetAllReportNames()
                if names is None:
                    raise BackendCommandError("Cannot verify existing report names")
                if isinstance(names, str):
                    names = [names]
                existing = {n.casefold() for n in names}
                if kwargs["plot_name"].casefold() in existing:
                    raise BackendCommandError(
                        f"Report {kwargs['plot_name']!r} already exists. Choose a new name or "
                        "export the saved report with report_name"
                    )
            report = post.create_report(**kwargs)
            if not report:
                raise BackendCommandError("create_report returned False")
            actual = _resolve_report_name(report)
            if actual.casefold() in existing:
                raise BackendCommandError(f"AEDT returned an existing report {actual!r}")
            return report, actual

        def _export_new_image(name, actual):
            # PyAEDT can return True even when AEDT never wrote an image. Stage the
            # actual plot name in isolation so a previous run cannot count as success.
            if not actual or any(c in actual for c in '\\/:*?"<>|'):
                raise BackendCommandError("AEDT returned an invalid plot filename")
            destination = out_dir / (name + ".jpg")
            if borrowed:
                _destination(destination)
            with TemporaryDirectory(dir=out_dir) as stage:
                image = Path(stage) / (actual + ".jpg")
                exported = post.export_report_to_jpg(
                    stage + os.sep, actual, width=width, height=height, image_format="jpg",
                )
                if exported is False or not image.is_file() or not image.stat().st_size:
                    raise BackendCommandError(f"No image was exported for {actual!r}")
                if borrowed:
                    _publish(image, destination)
                else:
                    image.replace(destination)
            return destination, exported

        if raw_specs:
            if not isinstance(raw_specs, (list, tuple)) or len(raw_specs) > 25:
                raise BackendCommandError("report_specs must be a list of at most 25 objects")
            files_custom: dict[str, Any] = {}
            errors_custom: list[str] = []

            def _custom_kwargs(item: Mapping[str, Any], report_name: str) -> dict[str, Any]:
                expressions = item.get("expressions")
                if isinstance(expressions, str):
                    expressions = [expressions]
                if (not isinstance(expressions, list) or not expressions
                        or any(not isinstance(expr, str) or not expr.strip()
                               for expr in expressions)):
                    raise BackendCommandError("expressions must be a non-empty string list")
                primary = _optional_text(item, "primary_sweep_variable")
                plot_type = _optional_text(item, "plot_type")
                if not primary or not plot_type:
                    raise BackendCommandError(
                        "primary_sweep_variable and plot_type are required"
                    )
                values: dict[str, Any] = {
                    "expressions": expressions,
                    "setup_sweep_name": _optional_text(item, "setup_sweep_name")
                    or ("%s : LastAdaptive" % setup_name),
                    "variations": dict(item.get("variations") or {}),
                    "primary_sweep_variable": primary,
                    "report_category": _optional_text(item, "report_category")
                    or "Far Fields",
                    "plot_type": plot_type,
                    "plot_name": report_name,
                    "show": False,
                }
                context = _optional_text(item, "context")
                if context:
                    values["context"] = context
                secondary = _optional_text(item, "secondary_sweep_variable")
                if secondary:
                    values["secondary_sweep_variable"] = secondary
                return values

            for index, spec in enumerate(raw_specs):
                if not isinstance(spec, Mapping):
                    errors_custom.append("report_specs[%d] is not an object" % index)
                    continue
                name = _optional_text(spec, "name")
                if not name or any(char in name for char in "\\/:*?\"<>|"):
                    errors_custom.append("report_specs[%d] has an invalid name" % index)
                    continue
                try:
                    overlay_specs = spec.get("overlay_specs") or []
                    if not isinstance(overlay_specs, (list, tuple)) or len(overlay_specs) > 5:
                        raise BackendCommandError("overlay_specs must be a list of at most 5 objects")
                    for overlay_index, overlay in enumerate(overlay_specs):
                        if not isinstance(overlay, Mapping):
                            raise BackendCommandError(
                                "overlay_specs[%d] is not an object" % overlay_index
                            )
                    kwargs = _custom_kwargs(spec, name)
                    rep, actual_report_name = _create_image_report(kwargs)
                    overlay_names: list[str] = []
                    keep_base = False
                    try:
                        for overlay_index, overlay in enumerate(overlay_specs):
                            overlay_name = _optional_text(overlay, "name")
                            if (not overlay_name
                                    or any(char in overlay_name for char in "\\/:*?\"<>|")):
                                raise BackendCommandError(
                                    "overlay_specs[%d] has an invalid name" % overlay_index
                                )
                            overlay_kwargs = _custom_kwargs(overlay, overlay_name)
                            _, overlay_actual = _create_image_report(overlay_kwargs)
                            overlay_names.append(overlay_actual)
                            report_setup = getattr(post, "oreportsetup", None)
                            if report_setup is None:
                                raise BackendCommandError(
                                    "post processor does not expose oreportsetup"
                                )
                            # Copy the source trace as static data and paste it into
                            # the base report. This is the native AEDT equivalent of
                            # "copy trace data -> paste into target report", and it
                            # is the only way to overlay traces whose primary sweeps
                            # differ (e.g. E-plane Theta and H-plane Phi).
                            report_setup.CopyTracesData(
                                overlay_actual,
                                list(overlay_kwargs["expressions"]),
                            )
                            report_setup.PasteTraces(actual_report_name)
                        trace_style_applied = _style_report_traces(
                            rep, len(overlay_specs) + 1
                        )
                        # Force the report to redraw trace styles; in non-graphical
                        # AEDT builds the live trace can otherwise keep its cached look.
                        try:
                            _report_setup = getattr(post, "oreportsetup", None)
                            if _report_setup is not None:
                                try:
                                    _report_setup.ClearAllMarkers(actual_report_name)
                                except Exception:  # noqa: BLE001
                                    pass
                                _report_setup.UpdateTraces()
                        except Exception:  # noqa: BLE001 - best-effort redraw
                            pass
                        trace_names = [
                            str(getattr(trace, "name", ""))
                            for trace in list(getattr(rep, "traces", []) or [])
                        ]
                        target_path, exported = _export_new_image(name, actual_report_name)
                        keep_base = keep_report
                    finally:
                        for overlay_name in overlay_names:
                            _drop_report(post, overlay_name)
                        if not keep_base:
                            _drop_report(post, actual_report_name)
                    files_custom[name] = {
                        "path": str(target_path),
                        "exists": target_path.is_file(),
                        "export_returned": str(exported)[:300],
                        "report_name": actual_report_name,
                        "overlay_count": len(overlay_specs),
                        "trace_style_applied": trace_style_applied,
                        "trace_names": trace_names,
                        "kept_report": actual_report_name if keep_report else None,
                    }
                except Exception as exc:  # noqa: BLE001 - report each custom spec
                    errors_custom.append(
                        "%s: %s: %s" % (name or "spec_%d" % index,
                                        type(exc).__name__, str(exc)[:300])
                    )
            if not files_custom:
                raise BackendCommandError(
                    "no custom report image was exported; errors: %s"
                    % "; ".join(errors_custom)[:1000]
                )
            return {
                "target": _target_dict(target),
                "project_name": getattr(app, "project_name", None),
                "design_name": getattr(app, "design_name", None),
                "report_specs": list(raw_specs),
                "files": files_custom,
                "errors": errors_custom,
                "read_only": not keep_report,
            }
        # Preferred path: export an already-saved native report, preserving the
        # operator's 5-degree sampling, dual traces, legend and axes exactly.
        report_name = _optional_text(arguments, "report_name")
        if report_name:
            if any(char in report_name for char in "\\/:*?\"<>|"):
                raise BackendCommandError("report_name contains an invalid filename character")
            target_path = out_dir / (report_name + ".jpg")
            try:
                exported = post.export_report_to_jpg(
                    str(out_dir) + "\\", report_name,
                    width=width, height=height, image_format="jpg",
                )
            except Exception as exc:  # noqa: BLE001
                raise BackendCommandError(
                    "saved report %r could not be exported: %s: %s"
                    % (report_name, type(exc).__name__, str(exc)[:500])
                ) from exc
            if not target_path.is_file():
                raise BackendCommandError(
                    "saved report %r export did not produce %s (returned %r)"
                    % (report_name, target_path, exported)
                )
            return {
                "target": _target_dict(target),
                "project_name": getattr(app, "project_name", None),
                "design_name": getattr(app, "design_name", None),
                "report_name": report_name,
                "files": {
                    report_name: {
                        "path": str(target_path),
                        "exists": True,
                        "export_returned": str(exported)[:300],
                    }
                },
                "errors": [],
                "read_only": True,
                "preserved_saved_report": True,
            }
        setup_sweep = "%s : LastAdaptive" % setup_name
        tag = frequency.removesuffix("GHz").removesuffix("ghz")
        files: dict[str, Any] = {}
        errors: list[str] = []

        def _make(name: str, kind: str, variations: Mapping[str, Any],
                  primary: str, secondary: str | None = None) -> None:
            try:
                kwargs: dict[str, Any] = {
                    "expressions": "dB(GainTotal)",
                    "setup_sweep_name": setup_sweep,
                    "variations": dict(variations),
                    "primary_sweep_variable": primary,
                    "report_category": "Far Fields",
                    "plot_type": kind,
                    "context": "InfiniteSphere",
                    "plot_name": name,
                    "show": False,
                }
                if secondary:
                    kwargs["secondary_sweep_variable"] = secondary
                _, report_name = _create_image_report(kwargs)
                keep_base = False
                try:
                    target_path, exported = _export_new_image(name, report_name)
                    keep_base = keep_report
                finally:
                    if not keep_base:
                        _drop_report(post, report_name)
                files[name] = {
                    "path": str(target_path),
                    "exists": target_path.is_file(),
                    "export_returned": str(exported)[:300],
                    "kept_report": report_name if keep_report else None,
                }
            except Exception as exc:  # noqa: BLE001 - report every plot independently
                errors.append("%s: %s: %s" % (name, type(exc).__name__, str(exc)[:300]))

        if "3d" in plots:
            _make(
                "P3D_%s" % tag, "3D Polar Plot",
                {"Freq": [frequency], "Theta": ["All"], "Phi": ["All"]},
                "Phi", "Theta",
            )
        if "e" in plots:
            # ``Polar Plot`` uses a linear dBi radius and looks like a straight
            # line for a typical pattern.  AEDT's ``Radiation Pattern`` is the
            # native dB-radial plot that the GUI's Copy Image produces.
            _make(
                "PE_%s" % tag, "Radiation Pattern",
                {"Freq": [frequency], "Phi": ["0deg"], "Theta": ["All"]},
                "Theta",
            )
        if "h" in plots:
            # A Radiation Pattern for an omni H-cut has only ~0.5 dB of radial
            # variation; AEDT then chooses a linear-dBi radius and more than
            # 360 degrees of Phi wraps, producing a star artefact.  The native
            # rectangular Far-Fields report is the correct presentation here:
            # X = Phi 0..360, Y = dB(GainTotal).
            _make(
                "PH_%s" % tag, "Rectangular Plot",
                {"Freq": [frequency], "Theta": ["90deg"], "Phi": ["All"]},
                "Phi",
            )
        if not files:
            raise BackendCommandError(
                "no report image was exported; errors: %s" % "; ".join(errors)[:1000]
            )
        return {
            "target": _target_dict(target),
            "project_name": getattr(app, "project_name", None),
            "design_name": getattr(app, "design_name", None),
            "setup_name": setup_name,
            "frequency": frequency,
            "plots": sorted(plots),
            "files": files,
            "errors": errors,
            "read_only": not keep_report,
        }

    def _export_snapshot(
        self, target: AedtTarget, arguments: Mapping[str, Any], *, fields_only: bool,
    ) -> dict[str, Any]:
        """Read only a private copy. Never attach a field export to a user's open design."""
        from aedt_guard.field_snapshot import (
            check_export_paths, create_output_directory, snapshot_project, verify_snapshot_source,
        )
        from aedt_guard.saved_fields import export_saved_fields, validate_export_request
        from aedt_guard.saved_results import export_batch, needs_results, parse_batch

        source = _required_text(arguments, "project_path")
        design = _required_text(arguments, "design_name")
        output = _required_text(arguments, "output_dir")
        check_export_paths(project_path=source, output_dir=output, points_file=arguments.get("points_file"))
        if fields_only:
            request = validate_export_request(
                solution=_required_text(arguments, "solution"),
                frequencies_ghz=arguments.get("frequencies_ghz"),
                points_mm=arguments.get("points_mm"), points_file=arguments.get("points_file"),
                fields=arguments.get("fields"), components=arguments.get("components"),
            )
        else:
            batch = parse_batch(arguments.get("exports"))
        if self._real_aedt:
            from aedt_guard import managed
            managed.enforce_target(target)
        desktop = self._desktop_for(target)
        pid = desktop.aedt_process_id
        if self._real_aedt:
            owner = _existing_target_owner({"aedt_process_id": pid, "new_desktop": False})

        def verify_session():
            if self._real_aedt:
                try:
                    same = _existing_target_owner({"aedt_process_id": pid, "new_desktop": False}) == owner
                except BackendCommandError:
                    same = False
                if not same:
                    # Do not let PyAEDT's lazy desktop accessor reconnect or launch a
                    # replacement on this port when a session has disappeared.
                    self._desktop = self._bound_target = None
                    self._apps.clear()
                    self._project_paths.clear()
                    self._official.clear_local_state()
                    raise BackendCommandError("The original AEDT process exited during export")
            if desktop.aedt_process_id != pid:
                raise BackendCommandError("The AEDT process changed during export")

        version = desktop.aedt_version_id

        def require_empty_session() -> None:
            verify_session()
            if list(_read_value(desktop, "project_list")):
                raise BackendCommandError("Use an empty managed AEDT instance for snapshot export")
            # 2023 R1 has no desktop-wide activity query. Demand zero projects
            # before opening the copy and use native non-forced close below.
            if version != "2023.1":
                require_idle_desktop(desktop)

        require_empty_session()
        out = create_output_directory(output)
        clone, provenance = snapshot_project(
            source, out, arguments.get("expected_project_sha256"),
            include_results=fields_only or needs_results(batch),
        )
        provenance.update(aedt=version, design=design, aedt_pid=pid)
        if self._real_aedt:
            provenance["pyaedt"] = _AUDITED_PYAEDT_VERSION
        require_empty_session()  # A large results tree can take minutes to copy.

        def confirm_snapshot(project: Any) -> None:
            if (not project or project.GetName() != clone.stem
                    or (Path(project.GetPath()) / clone.name).resolve(strict=True) != clone):
                raise BackendCommandError("AEDT did not bind to the requested project snapshot")

        native = desktop.odesktop
        # AEDT may open the project successfully and return None.
        native.OpenProject(str(clone))
        confirm_snapshot(native.GetActiveProject())
        close_attempted = False

        def close_snapshot() -> None:
            nonlocal close_attempted
            close_attempted = True
            verify_session()
            confirm_snapshot(native.GetActiveProject())
            if version == "2023.1":
                native.CloseProjectNoForce(clone.stem)
            else:
                require_idle_desktop(desktop)
                native.CloseProject(clone.stem)
            verify_session()
            if clone.stem in native.GetProjectList():
                raise BackendCommandError("Could not confirm snapshot closure")

        def finish_export() -> None:
            close_snapshot()
            verify_snapshot_source(provenance)

        try:
            if design not in desktop.design_list(clone.stem) or desktop.design_type(clone.stem, design) != "HFSS":
                raise BackendCommandError("Select an existing HFSS design in the saved project")
            kwargs = self._connection_kwargs(self._bound_target or target)
            kwargs.update(project=str(clone), design=design)
            app = (_default_hfss_factory(desktop, **kwargs) if self._hfss_factory is None
                   else self._hfss_factory(**kwargs))
            _assert_app_on_verified_desktop(app, desktop)
            confirm_snapshot(app.oproject)
            if app.design_name != design:
                raise BackendCommandError("HFSS selected a different design in the snapshot")
            if fields_only:
                result = export_saved_fields(
                    app, output_dir=out, provenance=provenance, before_manifest=finish_export, **request,
                )
            else:
                result = export_batch(
                    app, output_dir=out, provenance=provenance, before_manifest=finish_export,
                    batch=batch,
                )
            return {**result, "target": _target_dict(target), "snapshot_closed": True}
        finally:
            if not close_attempted:
                close_snapshot()

    def _close_projects(
        self,
        desktop: Any,
        target: AedtTarget,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        project_names = arguments.get("project_names")
        if not isinstance(project_names, list) or not project_names:
            raise BackendCommandError("project_names must be a non-empty list")
        if any(not isinstance(name, str) or not name.strip() for name in project_names):
            raise BackendCommandError(
                "project_names must contain only non-empty strings"
            )
        save = arguments.get("save", False)
        if not isinstance(save, bool):
            raise BackendCommandError("save must be a boolean")

        # AEDT 2023 R1 lacks the desktop-wide activity query. Its native
        # CloseProjectNoForce operation refuses to close a running project.
        legacy_no_force = getattr(desktop, "aedt_version_id", None) == "2023.1" and not save
        available = [str(item) for item in _read_value(desktop, "project_list")]
        expected = arguments.get("expected_project_paths")
        if expected is not None:
            if (not isinstance(expected, dict) or set(expected) != set(project_names)
                    or len(set(project_names)) != len(project_names)):
                raise BackendCommandError("expected_project_paths must cover every distinct project")
            # Verify the entire batch before the first close. Matching a stem alone
            # could discard an operator's unrelated project of the same name.
            for name in project_names:
                path = expected[name]
                if (name not in available or not isinstance(path, str) or not Path(path).is_absolute()
                        or Path(path).suffix.lower() != ".aedt" or Path(path).stem != name):
                    raise BackendCommandError("Cannot verify the exact project requested for cleanup")
                location = desktop.project_path(name)
                if not isinstance(location, (str, Path)) or not Path(location).is_absolute():
                    raise BackendCommandError("Cannot determine the open project path")
                actual = Path(location)
                if actual.suffix.lower() != ".aedt":
                    actual /= name + ".aedt"
                if actual.resolve() != Path(path).resolve():
                    raise BackendCommandError("Open project path does not match expected_project_paths")
        closed = []
        not_found = []
        for raw_name in project_names:
            name = raw_name.strip()
            if name not in available:
                not_found.append(name)
                continue
            if legacy_no_force:
                desktop.odesktop.CloseProjectNoForce(name)
                available = [str(item) for item in _read_value(desktop, "project_list")]
                if name in available:
                    raise BackendCommandError(f"AEDT refused non-forced close of project {name!r}")
                closed.append(name)
                continue
            try:
                require_idle_desktop(desktop)
            except CapabilityError as exc:
                raise BackendCommandError(str(exc)) from exc
            if save and not desktop.save_project(name):
                raise BackendCommandError(f"could not confirm save before closing project {name!r}")
            desktop.odesktop.CloseProject(name)
            available.remove(name)
            closed.append(name)
        self._apps = {
            key: app for key, app in self._apps.items() if key[0] not in closed
        }
        return {
            "target": _target_dict(target),
            "closed": closed,
            "not_found": not_found,
            "remaining": [str(item) for item in _read_value(desktop, "project_list")],
            "saved_before_close": save,
        }


