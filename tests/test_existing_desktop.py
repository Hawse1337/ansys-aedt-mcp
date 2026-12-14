"""Existing AEDT window tests. No real process, COM registration or solver is touched."""
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aedt_guard import existing_desktop as existing
from aedt_target import AedtTarget


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))
    editor = Mock(spec_set=["ExportModelImageToFile"])
    editor.ExportModelImageToFile.side_effect = lambda path, *args: Path(path).write_bytes(b"model")
    setup = Mock(spec_set=["GetAllReportNames", "ExportToFile", "ExportImageToFile"])
    setup.GetAllReportNames.return_value = ("S11", "Gain")
    setup.ExportToFile.side_effect = lambda _, path, flag: Path(path).write_bytes(b"f,S11\n1,-10\n")
    setup.ExportImageToFile.side_effect = lambda _, path, w, h: Path(path).write_bytes(b"report")
    design = SimpleNamespace(GetName=lambda: "HFSS1", GetDesignType=lambda: "HFSS",
                             GetModule={"ReportSetup": setup}.get, GetActiveEditor=lambda: editor)
    project = SimpleNamespace(GetName=lambda: "P", GetActiveDesign=lambda: design,
                              GetTopDesignList=lambda: ["HFSS;HFSS1"], GetPath=lambda: str(tmp_path))
    return SimpleNamespace(GetProcessID=lambda: 5264, GetVersion=lambda: "2023.1.0",
                           GetActiveProject=lambda: project, GetProjects=lambda: (project,),
                           GetProjectList=lambda: ("P",))


def read(desktop, command, **args):
    return existing.read_existing(desktop, pid=5264, port=None, target=AedtTarget("pid", 5264),
                                  version="2023.1", command=command, arguments=args)


def rot(labels, desktop):
    objects = [SimpleNamespace(GetDisplayName=lambda *args, name=name: name) for name in labels]
    table = SimpleNamespace(EnumRunning=lambda: objects,
                            GetObject=Mock(return_value=SimpleNamespace(QueryInterface=lambda _: desktop)))
    return SimpleNamespace(GetRunningObjectTable=lambda: table, CreateBindCtx=lambda _: None, IID_IDispatch=1)


@pytest.mark.parametrize("prefix", ["", "!Ansoft.", "Ansoft.", "!"])
def test_rot_requires_exact_running_pid_and_version(desktop, prefix):
    label = prefix + "ElectronicsDesktop.2023.1.0:5264"
    api = rot([label + "0", "Other:5264", label.replace("2023.1", "2024.1")], desktop)
    assert existing._find_rot(5264, "2023.1", api, lambda o: o) is None
    api.GetRunningObjectTable().GetObject.assert_not_called()
    api = rot([label, label + "1"], desktop)
    assert existing._find_rot(5264, "2023.1", api, lambda o: o) is desktop
    api = rot([label, label], desktop)
    with pytest.raises(ValueError, match="More than one"):
        existing._find_rot(5264, "2023.1", api, lambda o: o)
    api.GetRunningObjectTable().GetObject.assert_not_called()
    desktop.GetProcessID = lambda: 52640
    with pytest.raises(ValueError, match="PID"):
        existing._find_rot(5264, "2023.1", rot([label], desktop), lambda o: o)


def test_native_port_is_strict(desktop):
    assert existing.native_grpc_port(desktop) is None
    for value in (0, -1, 65536, None, "50051", True, 50051.0):
        desktop.GetGrpcServerPort = lambda: value
        assert existing.native_grpc_port(desktop) is None
    desktop.GetGrpcServerPort = lambda: 50052
    assert existing.native_grpc_port(desktop) == 50052


def test_native_read_does_not_change_selection(desktop, tmp_path):
    result = read(desktop, "connect_to_aedt", project_name=str(tmp_path / "P.aedt"), design_name="HFSS1")
    assert result["pid"] == 5264 and result["read_only"] and not result["grpc"]
    assert read(desktop, "ping")["active_design"] == "HFSS1"
    assert read(desktop, "project_info")["design_type"] == "HFSS"
    assert read(desktop, "list_projects")["open_projects"] == ["P"]
    assert read(desktop, "list_designs", project_name="P")["designs"] == ["HFSS1"]
    with pytest.raises(ValueError, match="project"):
        read(desktop, "connect_to_aedt", project_name=str(tmp_path / "other" / "P.aedt"))
    with pytest.raises(ValueError, match="design"):
        read(desktop, "connect_to_aedt", design_name="Other")
    with pytest.raises(ValueError, match="read-only"):
        read(desktop, "analyze_design")
    desktop.GetActiveProject = lambda: None
    assert read(desktop, "ping")["active_project"] is None
    desktop.GetVersion = lambda: "2023.10"
    with pytest.raises(ValueError, match="version"):
        read(desktop, "ping")


def test_read_native_report_and_preserve_image(desktop, tmp_path):
    assert read(desktop, "read_existing_report")["reports"] == ["S11", "Gain"]
    detail = dict(report_name="S11", project_name="P", design_name="HFSS1")
    table = read(desktop, "read_existing_report", **detail, output_dir=str(tmp_path / "data"))
    assert table["rows"] == 1 and Path(table["files"][0]).read_bytes() == b"f,S11\n1,-10\n"
    jpg = read(desktop, "read_existing_report", **detail, format="jpg", output_dir=str(tmp_path / "jpg"))
    assert Path(jpg["files"][0]).read_bytes() == b"report"
    image = read(desktop, "export_report_image", **detail, output_dir=str(tmp_path / "img"))
    assert Path(image["files"]["S11"]["path"]).read_bytes() == b"report"
    with pytest.raises(ValueError, match="already exists"):
        read(desktop, "export_report_image", **detail, output_dir=str(tmp_path / "img"))
    with pytest.raises(ValueError, match="existing report"):
        read(desktop, "export_report_image", report_specs=[{}])
    with pytest.raises(ValueError, match="existing report"):
        read(desktop, "read_existing_report", report_name="missing", output_dir=str(tmp_path / "fail"))
    assert not (tmp_path / "fail").exists()


def test_no_viewer_or_overwrites(desktop, tmp_path):
    file = tmp_path / "model.jpg"
    result = read(desktop, "screenshot", path=str(file), open_viewer=True)
    assert not result["viewer_opened"] and base64.b64decode(result["data_base64"]) == file.read_bytes() == b"model"
    with pytest.raises(ValueError, match="already exists"):
        read(desktop, "screenshot", path=str(file))
    with pytest.raises(ValueError, match="state"):
        read(desktop, "screenshot", path=str(tmp_path / "state" / "bad.jpg"))
    assert not (tmp_path / "state").exists()


def test_missing_editor_does_not_activate_one(desktop, tmp_path):
    design = desktop.GetActiveProject().GetActiveDesign()
    del design.GetActiveEditor
    design.SetActiveEditor = Mock()
    with pytest.raises(ValueError, match="read-only editor"):
        read(desktop, "screenshot", path=str(tmp_path / "image.jpg"))
    design.SetActiveEditor.assert_not_called()
    assert not (tmp_path / "image.jpg").exists()


def test_named_field_screenshot_requires_a_saved_plot(desktop, tmp_path):
    design = desktop.GetActiveProject().GetActiveDesign()
    design.GetModule = {"FieldsReporter": SimpleNamespace(GetFieldPlotNames=lambda: ["Field1"])}.get
    params = dict(path=str(tmp_path / "field.jpg"), plot_type="field")
    with pytest.raises(ValueError, match="field plot"):
        read(desktop, "screenshot", **params, plot_name="Other")
    read(desktop, "screenshot", **params, plot_name="Field1")
    assert "Field1" in design.GetActiveEditor().ExportModelImageToFile.call_args.args[3]
