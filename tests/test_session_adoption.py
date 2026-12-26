"""End-to-end policy checks using fake Windows identities and a native desktop."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import pytest

from aedt_guard import adoption, existing_desktop, managed
from aedt_target import AedtTarget
import mcp_server
import pyaedt_backend as backend

PID = 5264
CREATED = 1000.000123
TARGET = AedtTarget("pid", PID)
ARGS = {"expected_create_time": CREATED}


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "guard"))
    monkeypatch.setenv("AEDT_MCP_ALLOW_UNMANAGED", "0")
    monkeypatch.delenv("AEDT_INSTALL_DIR", raising=False)
    exe = tmp_path / "ansysedt.exe"
    exe.touch()
    user = Mock()
    user.username.return_value = r"PC\operator"
    proc = Mock()
    proc.name.return_value = "ansysedt.exe"
    proc.username.return_value = user.username()
    proc.create_time.return_value = CREATED
    proc.exe.return_value = str(exe)
    proc.cmdline.return_value = [str(exe)]
    monkeypatch.setattr(adoption, "os", SimpleNamespace(name="nt", getpid=lambda: 11, environ={}))
    monkeypatch.setattr(adoption, "_session", lambda pid: 3)
    processes = Mock(side_effect=lambda pid=None: user if pid is None else proc)
    monkeypatch.setattr(adoption, "psutil", SimpleNamespace(Process=processes, Error=OSError))
    monkeypatch.setattr(managed, "_process_identity",
                        lambda pid: (proc.name(), proc.create_time()) if pid == PID else None)
    monkeypatch.setattr(backend, "_pid_launch_hints", lambda pid: (None, False))
    monkeypatch.setattr(adoption, "listeners", lambda pid: {50113})
    confirm = Mock()
    monkeypatch.setattr(adoption, "confirm", confirm)
    report = SimpleNamespace(GetAllReportNames=lambda: ["Gain"])
    design = SimpleNamespace(GetModule=lambda name: report, GetName=lambda: "A")
    project = SimpleNamespace(GetActiveDesign=lambda: design, GetName=lambda: "P")
    native = SimpleNamespace(GetVersion=lambda: "2023.1.0", GetProcessID=lambda: PID,
                             GetActiveProject=lambda: project, GetProjectList=lambda: ["P"])
    rot = Mock(return_value=native)
    monkeypatch.setattr(existing_desktop, "find_running_desktop", rot)
    desktop = SimpleNamespace(odesktop=native, port=50113, aedt_process_id=PID,
                              aedt_version_id="2023.1", release_desktop=Mock(return_value=True))
    factory = Mock(return_value=desktop)
    monkeypatch.setattr(backend, "_default_desktop_factory", factory)
    return SimpleNamespace(proc=proc, confirm=confirm, native=native, rot=rot, desktop=desktop,
                           factory=factory, broker=backend.PyAedtBackend(version="2023.1"))


def adopt(w):
    return w.broker.execute(TARGET, "adopt_aedt_session", ARGS)


def test_existing_unmanaged_window_requires_one_consent_then_survives_reconnect(window):
    w = window
    with pytest.raises(backend.BackendCommandError, match="adopt_aedt_session"):
        w.broker.execute(TARGET, "connect_to_aedt", {})
    w.rot.assert_not_called()
    original = {"pid": 86, "create_time": 825.0, "source": "aedt_launcher.spawn", "port": 5001}
    managed._write([original])
    result = adopt(w)
    assert result["access"] == "read_only" and result["adopted"] and result["connected"]
    assert managed._read()[0] == original
    assert adoption.active(TARGET)["adoption_verified"]
    assert not managed.mark_verified(pid=PID)
    assert not managed.is_managed(pid=PID)
    assert managed.managed_record(pid=PID)["verified"] is False
    assert adopt(w)["pid"] == PID
    w.confirm.assert_called_once()
    w.factory.assert_not_called()
    assert w.broker.session_pid is None
    assert w.broker.release()
    second = backend.PyAedtBackend(version="2023.1")
    assert second.execute(TARGET, "connect_to_aedt", {})["active_design"] == "A"
    assert second.execute(TARGET, "read_existing_report", {})["reports"] == ["Gain"]
    w.confirm.assert_called_once()
    for command in ["save_project", "analyze_design", "open_project", "run_approved_builder",
                    "export_saved_fields", "close_projects", "abort_analysis", "clear_aedt"]:
        with pytest.raises(backend.BackendCommandError):
            second.execute(TARGET, command, {})
    assert adoption.forget(PID, CREATED)
    assert managed._read() == [original]
    with pytest.raises(backend.BackendCommandError, match="expired"):
        second.execute(TARGET, "ping", {})


@pytest.mark.parametrize("reason", ["owner", "session", "pid_reuse", "exe", "background", "cancel", "race"])
def test_refuse_before_native_or_vendor_contact(window, monkeypatch, reason):
    w = window
    if reason == "owner":
        w.proc.username.return_value = r"PC\other"
    elif reason == "session":
        monkeypatch.setattr(adoption, "_session", lambda pid: 1 if pid == PID else 2)
    elif reason == "pid_reuse":
        w.proc.create_time.return_value += 0.1
    elif reason == "exe":
        w.proc.name.return_value = "other.exe"
    elif reason == "background":
        w.proc.cmdline.return_value = ["ansysedt.exe", "-ng"]
    elif reason == "cancel":
        w.confirm.side_effect = ValueError("cancelled")
    else:
        w.confirm.side_effect = lambda *a: setattr(w.proc.create_time, "return_value", CREATED + 0.01)
    with pytest.raises(backend.BackendCommandError):
        adopt(w)
    w.rot.assert_not_called()
    w.factory.assert_not_called()
    assert not managed.registry_path().exists()


def test_busy_window_is_untouched_and_never_registered(window):
    window.native.AreThereSimulationsRunning = lambda: True
    with pytest.raises(backend.BackendCommandError, match="running"):
        adopt(window)
    window.factory.assert_not_called()
    assert not managed.registry_path().exists()


def test_no_launch_flag_unique_listener_verified_and_borrowed_window_never_closed(window):
    w = window
    w.rot.return_value = None
    w.native.AreThereSimulationsRunning = lambda: 0
    assert adopt(w)["access"] == "guarded"
    w.factory.assert_called_once_with(version="2023.1", non_graphical=False, new_desktop=False,
                                      close_on_exit=False, machine="localhost", port=50113,
                                      _adopt_owner=(PID, CREATED))
    assert w.broker.execute(AedtTarget("port", 50113), "list_projects", {})["open_projects"] == ["P"]
    with pytest.raises(backend.BackendCommandError, match="without closing"):
        w.broker.execute(TARGET, "disconnect_from_aedt", {"close_desktop": True})
    for cmd in ("abort_analysis", "close_projects", "clear_aedt", "run_python_code"):
        with pytest.raises(backend.BackendCommandError):
            w.broker.execute(TARGET, cmd, {})
    w.native.AreThereSimulationsRunning = lambda: 1
    with pytest.raises(backend.BackendCommandError, match="running"):
        w.broker.execute(TARGET, "save_project", {})
    assert w.broker.session_pid is None
    assert w.broker.close_for_user_request()
    w.desktop.release_desktop.assert_called_once_with(close_projects=False, close_on_exit=False)
    assert adoption.active(TARGET)["access"] == "guarded"


@pytest.mark.parametrize("problem", ["ambiguous", "absent", "wrong_hint", "wrong_native", "busy", "version"])
def test_endpoint_proof_is_required_before_registration(window, monkeypatch, problem):
    w = window
    w.rot.return_value = None
    if problem == "ambiguous":
        monkeypatch.setattr(adoption, "listeners", lambda pid: {50202, 50113})
    elif problem == "absent":
        monkeypatch.setattr(adoption, "listeners", lambda pid: set())
    elif problem == "wrong_native":
        w.native.GetProcessID = lambda: PID + 1
    elif problem == "version":
        w.native.GetVersion = lambda: "2026.1"
    elif problem == "busy":
        w.native.AreThereSimulationsRunning = lambda: 1
    args = {**ARGS, "grpc_port": 50114 if problem == "wrong_hint" else None}
    with pytest.raises(backend.BackendCommandError):
        w.broker.execute(TARGET, "adopt_aedt_session", args)
    if problem in {"ambiguous", "absent", "wrong_hint"}:
        w.factory.assert_not_called()
    else:
        w.desktop.release_desktop.assert_called_once_with(close_projects=False, close_on_exit=False)
    assert not managed.registry_path().exists()


def test_cached_connection_must_recheck_process_and_grant(window, monkeypatch):
    w = window
    w.native.GetGrpcServerPort = lambda: 50113
    adopt(w)
    monkeypatch.setattr(adoption, "listeners", lambda pid: {5002})
    with pytest.raises(backend.BackendCommandError, match="ownership"):
        w.broker.execute(TARGET, "list_projects", {})
    w.proc.create_time.return_value += 0.01
    assert adoption.active(TARGET) is None
    with pytest.raises(backend.BackendCommandError, match="expired"):
        w.broker.execute(TARGET, "list_projects", {})


def test_not_allowed_to_overwrite_a_launch_or_broken_registry(window):
    managed.record_launch(pid=PID, port=50113)
    with pytest.raises(backend.BackendCommandError, match="already registered"):
        adopt(window)
    with pytest.raises(ValueError, match="operator-adopted"):
        adoption.forget(PID, CREATED)
    managed.registry_path().write_text("{", encoding="utf-8")
    with pytest.raises(backend.BackendCommandError):
        adopt(window)
    assert managed.registry_path().read_text() == "{"
    window.confirm.assert_not_called()


def test_mcp_roundtrip_does_not_open_project_and_debug_is_excluded(window, monkeypatch, tmp_path):
    commands = []
    async def execute(target, command, arguments, timeout):
        commands.append(command)
        if command == "export_report_image":
            return {"files": {"Gain": {"exists": True}}}
        return window.broker.execute(target, command, arguments)

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", execute)
    release = AsyncMock()
    monkeypatch.setattr(mcp_server.worker_client, "release_async", release)

    async def exercise():
        assert (await mcp_server.adopt_aedt_session(pid=PID, **ARGS))["adopted"]
        assert (await mcp_server.read_existing_report(pid=PID))["reports"] == ["Gain"]
        assert (await mcp_server.export_report_image("P", "A", str(tmp_path / "out"),
                                                     report_name="Gain", pid=PID))["exported"]
        assert "open_project" not in commands
        assert (await mcp_server.release_adopted_session(pid=PID, **ARGS))["released"]
        release.assert_awaited_once_with(TARGET)
        monkeypatch.setattr(mcp_server.mcp, "operator_debug", True)
        names = {tool.name for tool in await mcp_server.mcp.list_tools()}
        assert names.isdisjoint({"adopt_aedt_session", "read_existing_report", "release_adopted_session"})

    asyncio.run(exercise())
    lines = (managed.state_dir() / mcp_server.GUARD_AUDIT_NAME).read_text(encoding="utf-8").splitlines()
    assert {json.loads(line)["command"] for line in lines} == set(commands) | {"release_adopted_session"}


def test_shared_listener_does_not_prevent_borrowing_verified_com_object(window, monkeypatch):
    w = window
    w.native.GetGrpcServerPort = lambda: 2001
    w.native.AreThereSimulationsRunning = lambda: 0
    monkeypatch.setattr(backend, "_pid_launch_hints", lambda pid: (2001, False))
    result = adopt(w)
    assert result["port"] is None and result["access"] == "read_only"
    monkeypatch.setattr(adoption, "listeners", lambda pid: {2001})
    second = backend.PyAedtBackend(version="2023.1")
    assert second.execute(TARGET, "read_existing_report", {})["reports"] == ["Gain"]
    w.factory.assert_not_called()
    w.rot.return_value = None
    third = backend.PyAedtBackend(version="2023.1")
    with pytest.raises(backend.BackendCommandError, match="unavailable"):
        third.execute(TARGET, "connect_to_aedt", {})
    w.factory.assert_not_called()


def test_explicit_wrong_port_cannot_fall_back_to_com(window):
    window.native.GetGrpcServerPort = lambda: 2001
    with pytest.raises(backend.BackendCommandError, match="uniquely own"):
        window.broker.execute(TARGET, "adopt_aedt_session", dict(ARGS, grpc_port=2001))
    assert managed._read() == []


def test_revocation_after_listener_closed_does_not_need_network_access(window, monkeypatch):
    window.native.GetGrpcServerPort = lambda: 50113
    adopt(window)
    monkeypatch.setattr(adoption, "listeners", Mock(side_effect=AssertionError))
    assert adoption.forget(PID, CREATED)
    assert managed._read() == []
    window.desktop.release_desktop.assert_not_called()


def test_another_client_can_disconnect_after_revocation_and_new_grant_needs_consent(window):
    w = window
    adopt(w)
    other = backend.PyAedtBackend(version="2023.1")
    assert other.execute(TARGET, "connect_to_aedt", {})["connected"]
    assert adoption.forget(PID, CREATED)
    with pytest.raises(backend.BackendCommandError, match="expired"):
        other.execute(TARGET, "read_existing_report", {})
    assert other.execute(TARGET, "disconnect_from_aedt", {"close_desktop": False})["disconnected"]
    assert w.rot.call_count == 2
    assert adopt(w)["adopted"]
    assert w.confirm.call_count == 2
    untouched = backend.PyAedtBackend(version="2023.1")
    assert not untouched.execute(TARGET, "disconnect_from_aedt", {})["disconnected"]
    assert w.rot.call_count == 3
    assert adoption.active(TARGET)


def test_guarded_operations_go_through_normal_backend_and_recheck_identity(window, monkeypatch):
    w = window
    w.native.GetGrpcServerPort = lambda: 50113
    w.native.AreThereSimulationsRunning = lambda: 0
    assert adopt(w)["access"] == "guarded"
    ordinary = Mock(return_value={"status": "approval_required"})
    monkeypatch.setattr(w.broker, "_execute", ordinary)
    assert w.broker.execute(TARGET, "run_approved_builder", {})["status"] == "approval_required"
    ordinary.assert_called_once_with(TARGET, "run_approved_builder", {})
    w.native.GetProcessID = lambda: PID + 1
    with pytest.raises(backend.BackendCommandError, match="PID"):
        w.broker.execute(TARGET, "run_approved_builder", {})
    ordinary.assert_called_once()


@pytest.fixture
def report_window(window, tmp_path, monkeypatch):
    """An idle, borrowed desktop with an open HFSS design and a saved Gain report."""
    w = window
    w.native.GetGrpcServerPort = lambda: 50113
    w.native.AreThereSimulationsRunning = lambda: 0
    project = tmp_path / "P.aedt"
    project.touch()
    w.native.GetActiveProject().GetPath = lambda: str(tmp_path)
    design = w.native.GetActiveProject().GetActiveDesign()
    design.GetDesignType = lambda: "HFSS"
    w.desktop.project_list = ["P"]
    w.desktop.project_path = lambda name: str(tmp_path)
    w.desktop.design_list = lambda name: ["A"]
    w.desktop.design_type = lambda name, design_name: "HFSS"
    out = tmp_path / "images"

    def export(directory, name, **kwargs):
        image = Path(directory.rstrip("\\/")) / (name + ".jpg")
        image.write_bytes(b"native image")
        return str(image)

    post = SimpleNamespace(
        oreportsetup=design.GetModule("ReportSetup"),
        create_report=Mock(side_effect=lambda **kw: kw["plot_name"]),
        export_report_to_jpg=export, delete_report=Mock(return_value=True),
    )
    hfss = Mock(return_value=SimpleNamespace(
        desktop_class=w.desktop, odesign=design, post=post, project_name="P", design_name="A",
    ))
    monkeypatch.setattr(w.broker, "_hfss_factory", hfss)
    assert adopt(w)["access"] == "guarded"
    w.hfss, w.post = hfss, post
    w.project_path, w.images = project, out
    w.spec = {"name": "Cut", "expressions": ["dB(GainTotal)"], "plot_type": "Radiation Pattern",
              "primary_sweep_variable": "Theta", "variations": {"Freq": ["10GHz"], "Phi": ["0deg"]}}
    return w


@pytest.mark.parametrize("keep", [False, True])
def test_guarded_report_specs_export_through_adopted_hfss(report_window, monkeypatch, keep):
    """Exercise the MCP tool, adoption dispatch and actual image exporter."""
    w = report_window
    commands = []

    async def execute(target, command, arguments, timeout):
        commands.append(command)
        return w.broker.execute(target, command, arguments)

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", execute)
    result = asyncio.run(mcp_server.export_report_image(
        str(w.project_path), "A", str(w.images), report_specs=[w.spec], keep_report=keep, port=50113,
    ))
    assert commands == ["export_report_image"]
    assert result["exported"] and result["files"]["Cut"]["exists"]
    assert (w.images / "Cut.jpg").read_bytes() == b"native image"
    assert w.hfss.call_args.kwargs["port"] == 50113
    assert w.hfss.call_args.kwargs["new_desktop"] is False
    if keep:
        assert result["files"]["Cut"]["kept_report"] == "Cut"
        w.post.delete_report.assert_not_called()
    else:
        w.post.delete_report.assert_called_once_with("Cut")
    w.desktop.release_desktop.assert_not_called()


def test_guarded_default_plot_accepts_prefixed_design_and_keeps_plot(report_window):
    w = report_window
    w.native.GetActiveProject().GetActiveDesign().GetName = lambda: "HFSS;A"
    args = dict(project_name="P", design_name="A", output_dir=str(w.images),
                plots=["e"], keep_report=True)
    result = w.broker.execute(TARGET, "export_report_image", args)
    assert result["files"]["PE_10"]["kept_report"] == "PE_10"
    assert (w.images / "PE_10.jpg").read_bytes() == b"native image"
    assert not result["read_only"]
    w.post.delete_report.assert_not_called()


@pytest.mark.parametrize("problem", ["missing", "empty", "previous"])
def test_guarded_image_requires_a_new_nonempty_export(report_window, problem):
    w = report_window
    if problem == "previous":
        w.images.mkdir()
        (w.images / "Cut.jpg").write_bytes(b"old")

    def export(directory, name, **kwargs):
        if problem == "empty":
            (Path(directory) / (name + ".jpg")).touch()
        return True

    w.post.export_report_to_jpg = export
    args = dict(project_name="P", design_name="A", output_dir=str(w.images), report_specs=[w.spec])
    with pytest.raises(backend.BackendCommandError, match="Cut"):
        w.broker.execute(TARGET, "export_report_image", args)
    if problem == "previous":
        assert (w.images / "Cut.jpg").read_bytes() == b"old"
    else:
        assert not (w.images / "Cut.jpg").exists()
    w.post.delete_report.assert_called_once_with("Cut")


@pytest.mark.parametrize("inactive", ["project", "path", "design", "type"])
def test_guarded_report_creation_never_switches_active_target(report_window, inactive):
    w = report_window
    # P/A remains open but the operator has selected another project or design.
    project = w.native.GetActiveProject()
    if inactive == "project":
        w.native.GetProjectList = lambda: ["P", "Other"]
        w.desktop.project_list = ["P", "Other"]
        project.GetName = lambda: "Other"
    elif inactive == "path":
        project.GetPath = lambda: str(w.project_path.parent / "other")
    elif inactive == "type":
        project.GetActiveDesign().GetDesignType = lambda: "Maxwell 3D"
    else:
        w.desktop.design_list = lambda name: ["A", "B"]
        project.GetActiveDesign().GetName = lambda: "B"
    args = dict(project_name=str(w.project_path), design_name="A", output_dir=str(w.images),
                report_specs=[w.spec])
    with pytest.raises(backend.BackendCommandError):
        w.broker.execute(TARGET, "export_report_image", args)
    w.hfss.assert_not_called()
    w.post.create_report.assert_not_called()
    assert not w.images.exists()


def test_guarded_report_creation_preserves_existing_name(report_window):
    w = report_window
    args = dict(project_name=str(w.project_path), design_name="A", output_dir=str(w.images),
                report_specs=[dict(w.spec, name="Gain")])
    with pytest.raises(backend.BackendCommandError, match="Gain"):
        w.broker.execute(TARGET, "export_report_image", args)
    w.post.create_report.assert_not_called()
    w.post.delete_report.assert_not_called()
    assert not (w.images / "Gain.jpg").exists()


def test_guarded_overlay_collision_only_removes_our_new_report(report_window):
    w = report_window
    spec = dict(w.spec, overlay_specs=[dict(w.spec, name="gAin")])
    args = dict(project_name="P", design_name="A", output_dir=str(w.images),
                report_specs=[spec], keep_report=True)
    with pytest.raises(backend.BackendCommandError, match="already exists"):
        w.broker.execute(TARGET, "export_report_image", args)
    w.post.create_report.assert_called_once()
    w.post.delete_report.assert_called_once_with("Cut")


@pytest.mark.parametrize("options", [{}, {"plots": ["e"]}])
def test_guarded_new_report_plots_use_normal_backend(window, monkeypatch, tmp_path, options):
    window.native.GetGrpcServerPort = lambda: 50113
    window.native.AreThereSimulationsRunning = lambda: False
    assert adopt(window)["access"] == "guarded"
    ordinary = Mock(return_value={"files": {}})
    monkeypatch.setattr(window.broker, "_execute", ordinary)
    args = dict(options, project_name="P", design_name="A", output_dir=str(tmp_path / "images"))
    window.broker.execute(TARGET, "export_report_image", args)
    ordinary.assert_called_once_with(TARGET, "export_report_image", args)


def test_guarded_saved_report_still_uses_native_read_path(window, tmp_path, monkeypatch):
    window.native.GetGrpcServerPort = lambda: 50113
    window.native.AreThereSimulationsRunning = lambda: 0
    assert adopt(window)["access"] == "guarded"
    ordinary = Mock(side_effect=AssertionError("Must not create a report"))
    monkeypatch.setattr(window.broker, "_execute", ordinary)
    report = window.native.GetActiveProject().GetActiveDesign().GetModule("ReportSetup")
    report.ExportImageToFile = lambda name, path, width, height: Path(path).write_bytes(b"saved image")
    args = dict(project_name="P", design_name="A", report_name="Gain", output_dir=str(tmp_path / "jpg"))
    result = window.broker.execute(TARGET, "export_report_image", args)
    assert result["preserved_saved_report"] and result["access"] == "guarded"
    assert Path(result["files"]["Gain"]["path"]).read_bytes() == b"saved image"
    ordinary.assert_not_called()


@pytest.mark.parametrize("reason", ["read_only", "unknown", "running", "revoked"])
def test_report_creation_requires_current_idle_grant(window, monkeypatch, tmp_path, reason):
    window.native.GetGrpcServerPort = lambda: 50113
    if reason != "read_only":
        window.native.AreThereSimulationsRunning = lambda: 0
    assert adopt(window)["access"] == ("read_only" if reason == "read_only" else "guarded")
    if reason == "revoked":
        assert adoption.forget(PID, CREATED)
    else:
        # A previously read-only grant cannot auto-upgrade even when idle later.
        window.native.AreThereSimulationsRunning = lambda: {"unknown": None, "running": 1, "read_only": 0}[reason]
    ordinary = Mock(side_effect=AssertionError("Must not dispatch to the ordinary backend"))
    monkeypatch.setattr(window.broker, "_execute", ordinary)
    for options in ({}, {"plots": ["e"]}, {"report_specs": [{"name": "Cut"}]},
                    {"report_name": "Gain", "keep_report": True}):
        args = dict(options, project_name="P", design_name="A", output_dir=str(tmp_path / "images"))
        with pytest.raises(backend.BackendCommandError):
            window.broker.execute(TARGET, "export_report_image", args)
    ordinary.assert_not_called()
    assert not (tmp_path / "images").exists()


def test_only_unique_local_listeners_are_eligible(monkeypatch):
    def endpoint(port, owner=PID, host="127.0.0.1", state="LISTEN"):
        return SimpleNamespace(status=state, laddr=(host, port), pid=owner)
    endpoints = [endpoint(2001), endpoint(2001, PID + 1), endpoint(2002), endpoint(2002, None),
                 endpoint(2003, host="192.168.10.2"), endpoint(2004, state="ESTABLISHED"),
                 endpoint(50051), endpoint(50051, host="::1"), endpoint(50052, host="0.0.0.0")]
    monkeypatch.setattr(adoption.psutil, "net_connections", lambda kind: endpoints)
    assert adoption.listeners(PID) == {50051, 50052}


def test_approval_is_local_and_defaults_to_no(monkeypatch):
    import aedt_close_watcher

    answer = Mock(return_value=7)
    info = {"pid": PID, "exe": "ansysedt.exe"}
    state = SimpleNamespace(main_visible=True, busy_dialog=True)
    monkeypatch.setattr(aedt_close_watcher, "get_aedt_window_state", lambda pid: state)
    monkeypatch.setattr(adoption, "ctypes", SimpleNamespace(
        windll=SimpleNamespace(user32=SimpleNamespace(MessageBoxW=answer))))
    with pytest.raises(ValueError, match="visible"):
        adoption.confirm(info, "2023.1")
    answer.assert_not_called()
    state.busy_dialog = False
    with pytest.raises(ValueError, match="cancelled"):
        adoption.confirm(info, "2023.1")
    assert str(PID) in answer.call_args.args[1] and answer.call_args.args[3] & 0x100
    answer.return_value = 6
    adoption.confirm(info, "2023.1")


def test_borrowed_attach_does_not_restore_window_or_launch(monkeypatch):
    class Desktop:
        def untouched(self):
            raise AssertionError("vendor launch or RestoreWindow")
        _validate_port = _Desktop__initialize = untouched
        _Desktop__dispatch_win32 = _Desktop__run_student = check_starting_mode = untouched
        def _Desktop__init_desktop(self):
            if vendor.settings.restore_window_on_init:
                self.odesktop.RestoreWindow()
            self.aedt_version_id = self.odesktop.GetVersion()[:6]

    vendor = SimpleNamespace(Desktop=Desktop, launch_aedt=Desktop.untouched,
                             settings=SimpleNamespace(activate_on_init=True, restore_window_on_init=True,
                                                      grpc_local=True, grpc_listen_all=False, remote_api=False,
                                                      remote_rpc_session=None, use_lsf_scheduler=False))
    desktop = Desktop()
    desktop.new_desktop = False
    desktop.odesktop = SimpleNamespace(GetVersion=lambda: "2023.1.0", GetExeDir=lambda: "test")
    monkeypatch.setattr(backend, "_existing_target_owner", lambda kwargs: (PID, CREATED))
    with backend._attach_only_desktop(vendor, {"port": 50113}, verified_owner=(PID, CREATED),
                                      grpc_port_hint=50113, borrowed=True):
        desktop.check_starting_mode()
        assert desktop._validate_port() == 50113
        assert not vendor.settings.activate_on_init and not vendor.settings.restore_window_on_init
        desktop._Desktop__init_desktop()
        assert desktop.aedt_version_id == "2023.1"
        with pytest.raises(backend.BackendCommandError, match="launch"):
            vendor.launch_aedt()
    assert vendor.settings.activate_on_init and vendor.settings.restore_window_on_init
