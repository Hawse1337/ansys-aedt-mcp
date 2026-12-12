"""Use PyAEDT's real SolutionData class with only the native query stubbed."""
import csv
import hashlib
import json
import math
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard.pattern import read_sphere_grid
from aedt_guard.solution_cuts import export_solution_cuts


class Table:
    def __init__(self, expressions, variations, fault):
        self.traces = [expressions] if isinstance(expressions, str) else expressions

        def axis(key, values, unit):
            selection = variations[key][0]
            return values if selection == "All" else [float(selection.removesuffix(unit))]

        self.f = axis("Freq", [5, 8], "GHz")
        self.t = axis("Theta", [0, 90, 180], "deg")
        self.p = axis("Phi", [0, 90, 180, 270, 360], "deg")
        if fault == "freq":
            self.f = [6]
        if fault == "angle":
            self.p = [45]
        self.fault = fault

    def GetDesignVariableNames(self):
        return []

    def GetDataExpressions(self):
        return self.traces

    def GetSweepNames(self):
        return ["Phi", "Theta", "Freq"]

    def GetSweepUnits(self, name):
        if name == "Freq":
            return "Hz"
        return "rad" if self.fault != "unit" else "other"

    def GetSweepValues(self, name, convert):
        return {"Theta": list(map(math.radians, self.t)), "Phi": list(map(math.radians, self.p)),
                "Freq": [x * 1e9 for x in self.f]}[name]

    def IsDataComplex(self, expr):
        return False

    def GetRealDataValues(self, expr, convert):
        offset = 1 if expr == "dB(DirectivityTotal)" else 0
        return [-f - theta / 10 + offset for f, theta, _ in product(self.f, self.t, self.p)]

    def GetDataUnits(self, expr):
        return "dB"


@pytest.fixture
def app():
    from ansys.aedt.core.visualization.post.solution_data import SolutionData

    props = {"Type": "Infinite Sphere", "CS Definition": "Theta-Phi", "Coordinate System": "Global"}
    child = SimpleNamespace(GetPropValue=props.get)
    radiation = SimpleNamespace(GetChildNames=lambda: ["InfiniteSphere", "Other"], GetChildObject=lambda _: child)
    fixture = SimpleNamespace(
        existing_analysis_sweeps=["Setup : Sweep", "Setup : LastAdaptive"],
        available_variations=SimpleNamespace(nominal_values={"length": "1mm"}),
        odesign=SimpleNamespace(GetChildObject=lambda name: radiation), calls=[], fault=None,
    )

    def query(**kwargs):
        fixture.calls.append(kwargs)
        if fixture.fault == "missing" and kwargs["variations"]["Freq"] == ["8GHz"]:
            return False
        data = SolutionData([Table(kwargs["expressions"], kwargs["variations"], fixture.fault)])
        data.primary_sweep = kwargs["primary_sweep_variable"]
        return data

    fixture.post = SimpleNamespace(get_solution_data=query)
    return fixture


def test_direct_tool_dispatch_does_not_create_reports(app, tmp_path):
    from aedt_target import AedtTarget
    from pyaedt_backend import PyAedtBackend

    backend = PyAedtBackend(desktop_factory=lambda **kw: SimpleNamespace(), hfss_factory=lambda **kw: app)
    result = backend.execute(AedtTarget("port", 12345), "export_farfield_report", {
        "read_solution_data": True, "project_name": "A", "design_name": "HFSS",
        "output_dir": str(tmp_path), "setup_name": "Setup", "sweep_name": "Sweep",
        "cuts": ["sphere_grid"], "frequencies_ghz": [5],
    })
    assert result["new_solve"] is False
    assert result["cuts"]["sphere_grid@5GHz"]["exists"]
    assert len(app.calls) == 1


def test_full_cuts_read_only_and_evaluator_compatible(app, tmp_path):
    cuts = ["theta_phi0", "theta_phi90", "phi_theta90", "sphere_grid"]
    result = export_solution_cuts(app, output_dir=tmp_path, setup_name="Setup", sweep_name="Sweep",
                                  cuts=cuts, frequencies_ghz=[5, 8], include_directivity=True)
    assert result["new_solve"] is False
    assert len(result["files"]) == 16 and len(app.calls) == 8
    assert all(Path(file).is_file() and Path(file).parent == tmp_path for file in result["files"])
    assert set(result["cuts"]) == {f"{cut}@{f}GHz" for f in (5, 8) for cut in cuts}
    for call in app.calls:
        assert call["variations"]["length"] == ["1mm"]
        assert call["context"] == "InfiniteSphere" and call["setup_sweep_name"] == "Setup : Sweep"
        assert call["report_category"] == "Far Fields"
    grid = result["cuts"]["sphere_grid@5GHz"]
    theta, phi, gain = read_sphere_grid(grid["path"])
    assert theta == [0, 90, 180] and phi == [0, 90, 180, 270, 360]
    assert gain[1][0] == -14
    assert read_sphere_grid(grid["directivity_path"])[2][1][0] == -13
    horizontal = result["cuts"]["phi_theta90@8GHz"]
    with Path(horizontal["path"]).open(encoding="utf-8", newline="") as src:
        header, *rows = csv.reader(src)
    assert header == ["Freq [GHz]", "Theta [deg]", "Phi [deg]", "dB(GainTotal) []"]
    assert len(rows) == horizontal["rows"] == 5
    assert list(map(float, rows[1])) == [8, 90, 90, -17]


def test_all_frequencies_and_unique_sphere(app, tmp_path):
    app.odesign.GetChildObject("Radiation").GetChildNames = lambda: ["MySphere"]
    result = export_solution_cuts(app, output_dir=tmp_path, setup_name="Setup", cuts=["theta_phi0"])
    assert result["sphere_name"] == "MySphere" and len(result["files"]) == 2
    assert set(result["cuts"]) == {"theta_phi0@5GHz", "theta_phi0@8GHz"}
    assert app.calls[0]["expressions"] == ["dB(GainTotal)"]
    assert app.calls[0]["setup_sweep_name"] == "Setup : LastAdaptive"


def test_realized_gain_grid_and_sidecar(app, tmp_path):
    result = export_solution_cuts(
        app, output_dir=tmp_path, setup_name="Setup", cuts=["theta_phi90"],
        frequencies_ghz=[5], realized_gain_run_id="run1", realized_gain_sphere="Other",
    )
    grid = result["realized_gain_grid"]
    assert len(result["files"]) == 3 and grid["metadata_path"] in result["files"] and grid["path"] in result["files"]
    meta = json.loads(Path(grid["metadata_path"]).read_bytes())
    assert grid["sha256"] == meta["sha256"] == hashlib.sha256(Path(grid["path"]).read_bytes()).hexdigest()
    assert meta["run_id"] == "run1" and all(c["context"] == "Other" for c in app.calls)


@pytest.mark.parametrize("fault", ["freq", "angle", "unit", "missing"])
def test_no_partial_exports(app, tmp_path, fault):
    app.fault = fault
    with pytest.raises(ValueError):
        export_solution_cuts(app, output_dir=tmp_path, setup_name="Setup",
                             cuts=["theta_phi0"], frequencies_ghz=[5, 8])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("extra", [
    {"cuts": ["bad"]}, {"frequencies_ghz": [float("nan")]}, {"frequencies_ghz": [5, 5]},
    {"frequencies_ghz": []}, {"setup_name": "unknown"}, {"realized_gain_run_id": "id"},
    {"realized_gain_sphere": "missing"},
])
def test_invalid_requests_never_query(app, tmp_path, extra):
    with pytest.raises(ValueError):
        export_solution_cuts(app, output_dir=tmp_path, **({"setup_name": "Setup", "cuts": ["theta_phi0"]} | extra))
    assert not app.calls and not list(tmp_path.iterdir())


def test_no_overwrite(app, tmp_path):
    old = tmp_path / "theta_phi0@8GHz.csv"
    old.write_bytes(b"old")
    with pytest.raises(ValueError, match="pre-existing"):
        export_solution_cuts(app, output_dir=tmp_path, setup_name="Setup",
                             cuts=["theta_phi0"], frequencies_ghz=[5, 8])
    assert list(tmp_path.iterdir()) == [old] and old.read_bytes() == b"old"
