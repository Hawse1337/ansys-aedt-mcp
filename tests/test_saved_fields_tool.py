"""MCP through the real snapshot and exporter, with only AEDT itself faked."""
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import mcp_server
from aedt_target import AedtTarget
from pyaedt_backend import PyAedtBackend
from pyaedt_capabilities import CapabilityError


class Desktop:
    aedt_version_id = "2023.1"
    aedt_process_id = 111
    port = 51001

    def __init__(self):
        self.odesktop = self
        self.project_list = []
        self.closed = []
        self.exports = []
        self.project = None

    def OpenProject(self, path):
        self.path = Path(path)
        assert self.path.parent.name == "snapshot"
        if self.path.with_suffix(".aedtresults").exists():
            assert self.path.with_suffix(".aedtresults").joinpath("fields.bin").read_bytes() == b"solved"
        self.project_list.append(self.path.stem)
        self.project = SimpleNamespace(GetPath=lambda: str(self.path.parent), GetName=lambda: self.path.stem)
        # Some AEDT releases do not return a handle from OpenProject.
        return None

    def GetActiveProject(self):
        return self.project

    def GetProjectList(self):
        return list(self.project_list)

    def design_list(self, project):
        return ["Antenna"]

    def design_type(self, project, design):
        return "HFSS"

    def hfss(self, **kwargs):
        assert kwargs["project"] == str(self.path)
        assert not kwargs["new_desktop"] and not kwargs["close_on_exit"]
        assert kwargs["port"] == self.port
        return SimpleNamespace(
            oproject=self.project, design_name=kwargs["design"], desktop_class=self,
            existing_analysis_sweeps=["Setup1 : Sweep1"],
            modeler=SimpleNamespace(model_units="mm"), odesign=self,
            excitation_names=["Input"], export_touchstone=self.export_touchstone,
            export_variables_to_csv=self.export_variables_to_csv,
        )

    def export_touchstone(self, setup, sweep, output_file):
        assert (setup, sweep) == ("Setup1", "Sweep1")
        Path(output_file).write_text("# GHz S MA R 50\n14 0.1 3\n", encoding="ascii")
        return output_file

    def export_variables_to_csv(self, output_file):
        Path(output_file).write_text("Name,Value\nr,10mm\n", encoding="ascii")
        return True

    def GetModule(self, name):
        assert name == "FieldsReporter"
        return self

    def CalcStack(self, command):
        assert command == "clear"
        self.ops = []

    def EnterQty(self, field):
        assert field == "E"

    def CalcOp(self, op):
        self.ops.append(op)

    def ExportToFile(self, path, pts, solution, variation, options):
        self.exports.append(Path(path).name)
        assert variation == ["Freq:=", "14GHz", "Phase:=", "0deg"]
        assert self.ops[1] == "ScalarX"
        Path(path).write_text(
            f'Unit: "mm"\nScalar data "ScalarX({self.ops[0]}(<Ex,Ey,Ez>))"\n1 2 3 4\n',
            encoding="ascii",
        )

    def CloseProjectNoForce(self, name):
        self.closed.append(name)
        self.project_list.remove(name)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AEDT_GUARD_ENFORCE", "1")
    monkeypatch.delenv("AEDT_MCP_ALLOW_ARBITRARY_CODE", raising=False)
    monkeypatch.delenv("AEDT_GUARD_BUILDERS", raising=False)
    source = tmp_path / "Archive.aedt"
    source.write_bytes(b"source")
    results = source.with_suffix(".aedtresults")
    results.mkdir()
    (results / "fields.bin").write_bytes(b"solved")
    args = dict(
        project_path=str(source), design_name="Antenna", output_dir=str(tmp_path / "out"),
        solution="Setup1 : Sweep1", frequencies_ghz=[14], points_mm=[[1, 2, 3]],
        fields=["E"], components=["X"],
    )
    desktop = Desktop()
    backend = PyAedtBackend(desktop_factory=lambda **kw: desktop, hfss_factory=desktop.hfss)

    async def execute(target, command, arguments, timeout):
        assert command in {"export_saved_fields", "export_saved_results"}
        assert target == AedtTarget("port", desktop.port)
        return backend.execute(target, command, arguments)

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", execute)
    return desktop, args


def call(args):
    return asyncio.run(mcp_server.export_saved_fields(**args, port=51001))


def batch(args, exports):
    kwargs = {key: args[key] for key in ("project_path", "design_name", "output_dir")}
    return asyncio.run(mcp_server.export_saved_results(**kwargs, exports=exports, port=51001))


def test_batch_single_snapshot_and_manifest(setup, tmp_path):
    desktop, args = setup
    result = batch(args, [{"kind": "variables"}, {"kind": "touchstone", "setup_name": "Setup1",
                                                   "sweep_name": "Sweep1"}])
    assert result["new_solve"] is False and result["snapshot_closed"] and result["file_count"] == 2
    data = json.loads(Path(result["manifest"]).read_bytes())
    assert data["results_file_count"] == 1
    assert desktop.closed == ["Archive"]
    assert set(data["files_sha256"]) == {"01-variables/variables.csv", "02-touchstone/network.s1p"}
    for path, digest in data["files_sha256"].items():
        assert hashlib.sha256((Path(args["output_dir"]) / path).read_bytes()).hexdigest() == digest
    assert not (tmp_path / "state" / "approval_requests").exists()


def test_design_exports_without_a_solution(setup, tmp_path):
    desktop, args = setup
    project = tmp_path / "NotSolved.aedt"
    project.write_bytes(b"geometry")
    result = batch(dict(args, project_path=str(project)), [{"kind": "variables"}])
    data = json.loads(Path(result["manifest"]).read_bytes())
    assert data["source_results"] is None and data["snapshot_results"] is None
    assert data["results_file_count"] == 0 and desktop.closed == ["NotSolved"]


@pytest.mark.parametrize("requests", [
    [], [{"kind": "solve"}], [{"kind": "run_python_code"}],
    [{"kind": "profile", "setup_name": "S", "save": True}],
    [{"kind": "variables", "output": "../other"}], [{"kind": "field_plot"}],
    [{"kind": "report_data", "report_name": "Gain", "keep_report": True}],
    [{"kind": "farfield", "setup_name": "S", "frequencies_ghz": [float("nan")]}],
    [{"kind": "farfield", "setup_name": "S", "frequencies_ghz": [14, 14]}],
    [{"kind": "farfield", "setup_name": "S", "realized_gain_run_id": "run"}],
    [{"kind": "config"}] * 33,
])
def test_invalid_batch_rejected_before_copy_or_attach(setup, requests):
    desktop, args = setup
    with pytest.raises(ValueError):
        batch(args, requests)
    assert not Path(args["output_dir"]).exists() and desktop.project is None


def test_late_batch_error_closes_snapshot_without_success(setup):
    desktop, args = setup
    with pytest.raises(ValueError, match="Export 2"):
        batch(args, [{"kind": "variables"}, {"kind": "touchstone", "setup_name": "Missing",
                                              "sweep_name": "Unknown"}])
    assert desktop.closed == ["Archive"]
    assert not (Path(args["output_dir"]) / "exports.json").exists()


def test_replaced_process_never_certifies_an_export(setup):
    desktop, args = setup
    close = desktop.CloseProjectNoForce

    def replace(name):
        close(name)
        desktop.aedt_process_id += 1

    desktop.CloseProjectNoForce = replace
    with pytest.raises(ValueError, match="process changed"):
        batch(args, [{"kind": "variables"}])
    assert not (Path(args["output_dir"]) / "exports.json").exists()


def test_direct_tool_no_builder_or_approval(setup, tmp_path):
    desktop, args = setup
    pts = tmp_path / "reusable.pts"
    pts.write_bytes(b"Unit=mm\n1 2 3\n")
    result = call(dict(args, points_mm=None, points_file=str(pts)))
    assert result["snapshot_closed"] and result["new_solve"] is False
    manifest = json.loads(Path(result["manifest"]).read_bytes())
    assert manifest["source_project_sha256"] == hashlib.sha256(b"source").hexdigest()
    assert manifest["aedt"] == "2023.1" and manifest["npoints"] == 1
    assert desktop.exports == ["14GHz-EX-Real.fld", "14GHz-EX-Imag.fld"]
    assert desktop.closed == ["Archive"] and not desktop.project_list
    assert Path(args["project_path"]).read_bytes() == b"source"
    assert not (tmp_path / "state" / "approval_requests").exists()
    assert call(dict(args, output_dir=str(tmp_path / "second")))["snapshot_closed"]
    with pytest.raises((ValueError, FileExistsError)):
        call(args)


@pytest.mark.parametrize("target", [{}, {"pid": 111, "port": 51001}])
def test_exactly_one_target(setup, target):
    desktop, args = setup
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(mcp_server.export_saved_fields(**args, **target))
    assert not desktop.project_list and not Path(args["output_dir"]).exists()


@pytest.mark.parametrize("key", ["points_file", "project_path", "output_dir"])
def test_state_paths_rejected(setup, tmp_path, key):
    desktop, args = setup
    args[key] = str(tmp_path / "state" / "protected")
    with pytest.raises(ValueError, match="guard state"):
        call(args)
    assert desktop.project is None


def test_never_disturbs_occupied_or_running_session(setup):
    desktop, args = setup
    desktop.project_list.append("SomeoneElse")
    with pytest.raises(ValueError, match="empty managed"):
        call(args)
    desktop.project_list.clear()
    desktop.aedt_version_id = "2026.1"
    desktop.are_there_simulations_running = True
    with pytest.raises(CapabilityError, match="simulations are running"):
        call(args)
    assert not desktop.closed and not Path(args["output_dir"]).exists()


@pytest.mark.parametrize("key", ["design_name", "solution"])
def test_refuse_missing_design_or_sweep_and_close_only_copy(setup, key):
    desktop, args = setup
    args[key] = "Unknown"
    with pytest.raises(ValueError, match="existing"):
        call(args)
    assert desktop.closed == ["Archive"] and not desktop.exports
    assert not (Path(args["output_dir"]) / "field-export.json").exists()


def test_wrong_active_project_never_closed(setup):
    desktop, args = setup
    desktop.GetActiveProject = lambda: SimpleNamespace(GetName=lambda: "AnotherProject")
    with pytest.raises(ValueError, match="snapshot"):
        call(args)
    assert not desktop.closed
    assert not (Path(args["output_dir"]) / "field-export.json").exists()


def test_source_changed_during_export_withholds_success(setup):
    desktop, args = setup
    close = desktop.CloseProjectNoForce

    def change_source(name):
        close(name)
        Path(args["project_path"]).write_bytes(b"external change")

    desktop.CloseProjectNoForce = change_source
    with pytest.raises(ValueError, match="Source project changed"):
        call(args)
    assert desktop.closed == ["Archive"]
    assert not list(Path(args["output_dir"]).glob("*.fld"))
    assert not (Path(args["output_dir"]) / "field-export.json").exists()
