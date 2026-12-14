"""End-to-end policy checks using fake Windows identities and a native desktop."""
import asyncio
import json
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
        _Desktop__init_desktop = _validate_port = _Desktop__initialize = untouched
        _Desktop__dispatch_win32 = _Desktop__run_student = check_starting_mode = untouched

    vendor = SimpleNamespace(Desktop=Desktop, launch_aedt=Desktop.untouched)
    desktop = Desktop()
    desktop.new_desktop = False
    desktop.odesktop = SimpleNamespace(GetVersion=lambda: "2023.1.0", GetExeDir=lambda: "test")
    monkeypatch.setattr(backend, "_existing_target_owner", lambda kwargs: (PID, CREATED))
    with backend._attach_only_desktop(vendor, {"port": 50113}, verified_owner=(PID, CREATED),
                                      grpc_port_hint=50113, borrowed=True):
        desktop.check_starting_mode()
        assert desktop._validate_port() == 50113
        desktop._Desktop__init_desktop()
        assert desktop.aedt_version_id == "2023.1"
        with pytest.raises(backend.BackendCommandError, match="launch"):
            vendor.launch_aedt()
    assert Desktop._Desktop__init_desktop is Desktop.untouched
