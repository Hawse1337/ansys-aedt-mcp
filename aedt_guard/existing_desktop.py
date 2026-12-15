"""Read the current state of a user-owned AEDT window without changing its selection."""
from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from aedt_target import AedtTarget
from .field_snapshot import check_export_paths, create_output_directory, ensure_local_path
from .report_data import export_report_data
from .saved_fields import _publish

READ_COMMANDS = frozenset({
    "connect_to_aedt", "ping", "project_info", "list_projects", "list_designs",
    "read_existing_report", "export_report_image", "screenshot",
})


def _check_native(native, pid: int, version: str) -> None:
    actual = native.GetProcessID()
    if type(actual) is not int or actual != pid:
        raise ValueError("The live desktop PID differs from the requested PID")
    if not re.fullmatch(re.escape(version) + r"(?:\.\d+)*", str(native.GetVersion())):
        raise ValueError("The live desktop version differs from the requested version")


def _find_rot(pid, version, pythoncom, dispatch):
    # A worker normally uses its main thread (initialized on importing pythoncom).
    # If invoked from another thread, keep COM initialized for its lifetime.
    try:
        table = pythoncom.GetRunningObjectTable()
    except pythoncom.com_error as exc:
        if exc.hresult != -2147221008:  # CO_E_NOTINITIALIZED
            raise
        pythoncom.CoInitialize()
        table = pythoncom.GetRunningObjectTable()
    context = pythoncom.CreateBindCtx(0)
    # 2023 R1 registers ElectronicsDesktop.2023.1.0:PID without the ProgID prefix.
    pattern = re.compile(r"!?(?:Ansoft\.)?ElectronicsDesktop\." + re.escape(version)
                         + r"(?:\.\d+)*:" + str(pid), re.IGNORECASE)
    matches = []
    for moniker in table.EnumRunning():
        try:
            label = moniker.GetDisplayName(context, moniker)
        except pythoncom.com_error:
            # Unrelated application monikers may have no display name.
            continue
        if pattern.fullmatch(label):
            matches.append(moniker)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("More than one running AEDT object matches this PID and version")
    # Pass a live IDispatch pointer, never a ProgID that might launch an application.
    obj = table.GetObject(matches[0]).QueryInterface(pythoncom.IID_IDispatch)
    native = dispatch(obj)
    _check_native(native, pid, version)
    return native


def find_running_desktop(pid: int, version: str) -> object | None:
    """Bind only a matching live Windows ROT entry. No creation or fallback launch."""
    if type(pid) is not int or pid <= 0 or not isinstance(version, str) or not re.fullmatch(r"\d{4}\.\d+", version):
        raise ValueError("Select an explicit AEDT PID and version")
    if os.name != "nt":
        return None
    try:
        import pythoncom
        from win32com.client import Dispatch
    except ImportError:
        return None
    try:
        return _find_rot(pid, version, pythoncom, Dispatch)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not verify the running Windows AEDT object") from exc


def native_grpc_port(native) -> int | None:
    try:
        value = native.GetGrpcServerPort()
    except Exception:
        return None
    return value if type(value) is int and 0 < value <= 65535 else None


def _names(values):
    return [values] if isinstance(values, str) else list(values or ())


def _matches(project, requested):
    if not requested:
        return True
    if project is None:
        return False
    if requested == project.GetName():
        return True
    path = Path(requested).expanduser()
    if not path.is_absolute() or path.suffix.lower() != ".aedt":
        return False
    directory = project.GetPath()
    return bool(directory) and path.resolve() == (Path(directory) / (project.GetName() + ".aedt")).resolve()


def _design_name(design):
    # Some AEDT releases return a type prefix, as in GetTopDesignList().
    return design.GetName().rsplit(";", 1)[-1] if design is not None else None


def _active_selection(native, requested, wanted):
    project = native.GetActiveProject()
    if not _matches(project, requested):
        raise ValueError("Select the requested active project in AEDT first")
    design = project.GetActiveDesign() if project is not None else None
    if wanted and wanted != _design_name(design):
        raise ValueError("Select the requested active design in AEDT first")
    return project, design


def active_hfss_path(native, requested, wanted) -> str:
    """Verify the target of an adopted-window export without changing the GUI selection."""
    project, design = _active_selection(native, requested, wanted)
    if project is None or design is None or design.GetDesignType() != "HFSS":
        raise ValueError("Select an existing active HFSS design in AEDT first")
    directory = project.GetPath()
    if not directory or not Path(directory).is_absolute():
        raise ValueError("Cannot verify the active project's location")
    path = (Path(directory) / (project.GetName() + ".aedt")).resolve()
    if not path.is_file():
        raise ValueError("Cannot verify the active HFSS project file")
    return str(path)


def _list_designs(native, requested):
    # Desktop.design_list(name) uses SetActiveProject. Enumerate existing handles instead.
    projects = native.GetProjects() or ()
    entries = []
    for project in projects:
        if _matches(project, requested):
            names = [name.rsplit(";", 1)[-1] for name in _names(project.GetTopDesignList())]
            entries.append({"project": project.GetName(), "designs": names, "count": len(names)})
    if requested and len(entries) != 1:
        raise ValueError("The requested open project was not found or was ambiguous")
    result = {"projects": entries, "project_count": len(entries),
              "design_count": sum(entry["count"] for entry in entries)}
    if requested:
        result.update(entries[0])
    return result


def _destination(path):
    if not path:
        raise ValueError("Choose a new absolute output path")
    path = Path(path).expanduser()
    if any(part.lower().endswith((".aedt", ".aedtresults", ".aedb", ".aedt.lock", ".aedt.auto"))
           for part in path.parts):
        raise ValueError("Choose an output path outside the AEDT project")
    check_export_paths(project_path=str(path), output_dir=str(path), points_file=None)
    if os.path.lexists(path):
        raise ValueError("Choose a new output path, the requested one already exists")
    return path


def _image(path, render):
    with TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / "image.jpg"
        if render(pending) is False or not pending.is_file() or not ensure_local_path(pending).stat().st_size:
            raise ValueError("The requested image was not exported")
        data = pending.read_bytes()
        _publish(pending, path)
        return data


def needs_report_creation(args, *, image_only=True):
    return bool(args.get("report_specs") or args.get("keep_report")
                or (image_only and not args.get("report_name")))


def _report(design, args, image_only):
    name = args.get("report_name")
    if needs_report_creation(args, image_only=image_only):
        raise ValueError("Read-only access requires an existing report_name, without report_specs or keep_report")
    setup = design.GetModule("ReportSetup")
    names = _names(setup.GetAllReportNames())
    if not name:
        return {"reports": names, "count": len(names)}
    if name not in names:
        raise ValueError("Choose one existing report_name by its exact name")
    fmt = "jpg" if image_only else args.get("format", "csv")
    if fmt not in ("csv", "jpg"):
        raise ValueError("Choose csv or jpg")
    width, height = args.get("width", 1600), args.get("height", 1200)
    if fmt == "jpg" and not all(type(v) is int and 100 <= v <= 8000 for v in (width, height)):
        raise ValueError("width and height must be integers between 100 and 8000")
    output = create_output_directory(str(_destination(args.get("output_dir"))))
    if fmt == "csv":
        return export_report_data(SimpleNamespace(odesign=design), output_dir=output, report_name=name)
    path = output / "report.jpg"
    _image(path, lambda p: setup.ExportImageToFile(name, str(p), width, height))
    files = {name: {"path": str(path), "exists": True}} if image_only else [str(path)]
    return {"files": files, "report_name": name, "errors": [], "preserved_saved_report": True}


def _screenshot(design, args):
    from .design_exports import export_hfss_image

    kind = args.get("plot_type", "model")
    resolution = args.get("resolution", "1080p")
    if kind not in ("model", "field", "mesh") or resolution not in ("1080p", "4k"):
        raise ValueError("Choose model, field or mesh and 1080p or 4k")
    width, height = (3840, 2160) if resolution == "4k" else (1920, 1080)
    plot = args.get("plot_name") or None
    if bool(plot) != (kind != "model"):
        raise ValueError("Only named field and mesh plots require plot_name")
    path = Path(args.get("path") or "screenshot.jpg").expanduser().absolute()
    if path.suffix.lower() not in (".jpg", ".jpeg"):
        path = path.with_suffix(".jpg")
    _destination(path)
    get_editor = getattr(design, "GetActiveEditor", None)
    if not callable(get_editor):
        raise ValueError("This design has no read-only editor accessor. Export an existing report image instead.")
    editor = get_editor()
    if editor is None:
        raise ValueError("Select an existing model editor in AEDT before requesting a screenshot")
    plots = []
    if plot:
        plots = _names(design.GetModule("FieldsReporter").GetFieldPlotNames())
    app = SimpleNamespace(modeler=SimpleNamespace(oeditor=editor), post=SimpleNamespace(field_plots=plots))
    data = _image(path, lambda p: export_hfss_image(app, p, width=width, height=height, plot_name=plot))
    return {"path": str(path), "mime_type": "image/jpeg", "data_base64": base64.b64encode(data).decode("ascii"),
            "resolution": resolution, "plot_type": kind, "viewer_opened": False, "viewer_error": None}


def read_existing(native, *, pid: int, port: int | None, version: str, target: AedtTarget,
                  command: str, arguments: Mapping) -> dict:
    """Operate only on the supplied live desktop. Never activate, solve, save or close."""
    if command not in READ_COMMANDS:
        raise ValueError(f"{command} is unavailable on a read-only AEDT window")
    if target.value != (pid if target.kind == "pid" else port):
        raise ValueError("Requested target does not match the attached desktop")
    try:
        _check_native(native, pid, version)
        result = {"target": {"kind": target.kind, "value": target.value}, "read_only": True, "new_solve": False}
        requested = arguments.get("project_name") or arguments.get("project")
        wanted = arguments.get("design_name") or arguments.get("design")
        if command == "list_projects":
            names = _names(native.GetProjectList())
            return {**result, "open_projects": names, "count": len(names)}
        if command == "list_designs":
            return {**result, **_list_designs(native, requested)}
        project, design = _active_selection(native, requested, wanted)
        project_name = project.GetName() if project is not None else None
        design_name = _design_name(design)
        result.update(active_project=project_name, active_design=design_name)
        if command in {"connect_to_aedt", "ping", "project_info"}:
            if command == "project_info":
                result["projects"] = _names(native.GetProjectList())
            else:
                result.update(connected=True, aedt_version=version, pid=pid, port=port, grpc=port is not None)
            if command == "project_info" or wanted:
                result["design_type"] = design.GetDesignType() if design is not None else None
            return result
        if design is None:
            raise ValueError("Select an existing active design in AEDT")
        if command == "screenshot":
            return {**result, "project": project_name, "design": design_name, **_screenshot(design, arguments)}
        return {**result, "project_name": project_name, "design_name": design_name,
                **_report(design, arguments, command == "export_report_image")}
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Unable to read the existing AEDT window ({command}): {exc}") from exc
