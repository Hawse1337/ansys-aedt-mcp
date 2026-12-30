"""No vendor client, Windows ROT or process enumeration in these tests."""
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from aedt_guard import stop_channel as channel


@pytest.fixture
def session(monkeypatch):
    job = dict(pid=4211, target_birth=23.001, port=52400, version="2023.1",
               project_name="P", design_name="D", setup_name="S")
    owner = Mock(return_value=(4211, 23.001))
    hints = Mock(return_value=(52400, True))
    proc = SimpleNamespace(username=Mock(return_value="user"))
    me = SimpleNamespace(username=lambda: "user")
    monkeypatch.setattr(channel.backend, "_existing_target_owner", owner)
    monkeypatch.setattr(channel.backend, "_pid_launch_hints", hints)
    monkeypatch.setattr(channel.adoption, "listeners", lambda pid: {52400})
    monkeypatch.setattr(channel.adoption, "_session", lambda pid: 3)
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt", getpid=lambda: 100))
    monkeypatch.setattr(channel, "psutil", SimpleNamespace(Process=lambda pid=None: proc if pid else me))
    analysis = SimpleNamespace(GetSetups=lambda: ("S", "Other"))
    design = SimpleNamespace(GetName=lambda: "HFSS;D", GetModule=Mock(return_value=analysis))
    project = SimpleNamespace(GetName=lambda: "P", GetActiveDesign=lambda: design)
    native = SimpleNamespace(
        GetProcessID=lambda: 4211, GetVersion=lambda: "2023.1.0", GetGrpcServerPort=lambda: 52400,
        GetProjectList=lambda: ("P",), GetActiveProject=lambda: project,
        AreThereSimulationsRunning=Mock(return_value=1.0), StopSimulations=Mock(return_value=True),
    )
    rot = Mock(return_value=native)
    desktop = SimpleNamespace(odesktop=native, release_desktop=Mock(return_value=True))
    factory = Mock(return_value=desktop)
    monkeypatch.setattr(channel.existing_desktop, "find_running_desktop", rot)
    monkeypatch.setattr(channel.backend, "_default_desktop_factory", factory)
    return SimpleNamespace(job=job, owner=owner, hints=hints, proc=proc, design=design, analysis=analysis,
                           native=native, rot=rot, desktop=desktop, factory=factory,
                           authorize=Mock(return_value=True))


def test_rot_request_is_authorized_after_native_activity_probe(session):
    s = session
    calls = Mock()
    calls.attach_mock(s.native.AreThereSimulationsRunning, "running")
    calls.attach_mock(s.authorize, "authorize")
    calls.attach_mock(s.native.StopSimulations, "stop")
    result = channel.request_clean_stop(s.job, s.authorize)
    assert result["status"] == "requested" and "尚未确认" in result["message"]
    s.rot.assert_called_once_with(4211, "2023.1")
    s.factory.assert_not_called()
    s.design.GetModule.assert_called_once_with("AnalysisSetup")
    assert calls.mock_calls == [call.running(), call.authorize(), call.stop(True)]


@pytest.mark.parametrize("granted", [True, False])
def test_grpc_attach_by_verified_owner_only_releases_own_handles(session, granted):
    s = session
    s.rot.return_value = None
    s.authorize.return_value = granted
    s.desktop.release_desktop.side_effect = OSError()
    s.native.StopSimulations.return_value = "OK"
    result = channel.request_clean_stop(s.job, s.authorize)
    assert result["status"] == ("requested" if granted else "refused")
    s.factory.assert_called_once_with(version="2023.1", non_graphical=True, new_desktop=False,
                                      close_on_exit=False, machine="localhost", port=52400,
                                      _adopt_owner=(4211, 23.001))
    s.desktop.release_desktop.assert_called_once_with(close_projects=False, close_on_exit=False)
    assert s.native.StopSimulations.call_count == int(granted)


@pytest.mark.parametrize("problem", ["pid", "age", "operator", "session", "gui", "port", "listener",
                                     "no_setup", "no_design", "no_project", "version"])
def test_reject_before_any_attach(session, monkeypatch, problem):
    s = session
    if problem == "pid":
        s.job["pid"] = True
    elif problem == "age":
        s.job["target_birth"] += .00001
    elif problem == "operator":
        s.proc.username.return_value = "other"
    elif problem == "session":
        monkeypatch.setattr(channel.adoption, "_session", lambda pid: 1 if pid == 4211 else 9)
    elif problem == "gui":
        s.hints.return_value = (52400, False)
    elif problem == "port":
        s.job["port"] = 52401
    elif problem == "listener":
        monkeypatch.setattr(channel.adoption, "listeners", lambda pid: set())
    elif problem == "version":
        s.job["version"] = None
    else:
        s.job[problem.removeprefix("no_") + "_name"] = ""
    assert channel.request_clean_stop(s.job, s.authorize)["status"] == "refused"
    s.rot.assert_not_called()
    s.factory.assert_not_called()
    s.authorize.assert_not_called()
    s.native.StopSimulations.assert_not_called()


@pytest.mark.parametrize("problem", ["pid", "version", "port", "project", "shared", "design", "setup",
                                     "reused", "activity_unavailable", "stop_unavailable"])
def test_never_switch_or_retarget_an_ambiguous_desktop(session, problem):
    s = session
    if problem == "pid":
        s.native.GetProcessID = lambda: 4212
    elif problem == "version":
        s.native.GetVersion = lambda: "2026.1"
    elif problem == "port":
        s.native.GetGrpcServerPort = lambda: 52401
    elif problem == "project":
        s.job["project_name"] = "Q"
    elif problem == "shared":
        s.native.GetProjectList = lambda: ("P", "Q")
    elif problem == "design":
        s.design.GetName = lambda: "HFSS;D2"
    elif problem == "setup":
        s.analysis.GetSetups = lambda: ("Other",)
    elif problem == "reused":
        s.owner.side_effect = [(4211, 23.001), (4211, 23.002)]
    elif problem == "activity_unavailable":
        s.native.AreThereSimulationsRunning.side_effect = AttributeError("2023 R1")
    else:
        del s.native.StopSimulations
    assert channel.request_clean_stop(s.job, s.authorize)["status"] == "refused"
    s.authorize.assert_not_called()
    s.factory.assert_not_called()
    if problem != "stop_unavailable":
        s.native.StopSimulations.assert_not_called()


@pytest.mark.parametrize("running", [False, None, -1, 2, float("nan"), "1"])
def test_idle_unknown_or_multiple_solves_are_untouched(session, running):
    s = session
    s.native.AreThereSimulationsRunning.return_value = running
    assert channel.request_clean_stop(s.job, s.authorize)["status"] == "refused"
    s.authorize.assert_not_called()
    s.native.StopSimulations.assert_not_called()


@pytest.mark.parametrize("decision", [None, 1, "yes", OSError()])
def test_only_explicit_final_authorization_permits_stop(session, decision):
    s = session
    s.authorize.side_effect = [decision]
    assert channel.request_clean_stop(s.job, s.authorize)["status"] == "refused"
    s.authorize.assert_called_once_with()
    s.native.StopSimulations.assert_not_called()


@pytest.mark.parametrize("response", [False, None, 0, "failed", "unknown", TimeoutError()])
def test_uncertain_response_never_implies_exit_or_triggers_retry(session, response):
    s = session
    s.native.StopSimulations.side_effect = [response]
    assert channel.request_clean_stop(s.job, s.authorize)["status"] == "unknown"
    s.native.StopSimulations.assert_called_once_with(True)
    s.factory.assert_not_called()
