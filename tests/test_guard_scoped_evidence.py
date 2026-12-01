"""Regression cases for scoped receipts and native realized-gain evidence."""
import csv
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aedt_guard.coverage_export import QUANTITY, export_realized_gain_grid
from aedt_guard.evaluator import evaluate
from aedt_guard.sim import CampaignRunner, named_metrics
from aedt_guard.spec import new_spec, validate_spec
from aedt_guard.store import Store
from aedt_guard.worker_adapter import GuardedAdapter
from aedt_target import AedtTarget
from pyaedt_backend import PyAedtBackend


def spec():
    return new_spec("antenna", "HFSS", [5, 8], [
        {"id": "low", "kind": "s11", "unit": "dB", "operator": "<=", "target": -15, "band_ghz": [5, 6]},
        {"id": "high", "kind": "s11", "unit": "dB", "operator": "<=", "target": -10, "band_ghz": [7, 8]},
    ])


def artifacts(folder):
    curve = folder / "result.s1p"
    curve.write_text("# GHz S DB R 50\n5 -18 0\n6 -19 0\n7 -12 0\n8 -13 0\n")
    theta = folder / "gain.csv"
    theta.write_text("Theta [deg],dB(GainTotal) []\n0,-20\n90,3\n180,-20\n")
    return curve, theta


@pytest.mark.parametrize("multi", [True, False])
def test_limits_use_their_own_samples_and_keep_ids(tmp_path, multi):
    curve, theta = artifacts(tmp_path)
    archive = {"s11": curve}
    archive.update({"farfield": {"5": {"theta": theta}, "8": {"theta": theta}}} if multi
                   else {"theta_cuts": {"0": theta}})
    definition = spec()
    for _ in range(2):
        result = evaluate(archive, definition)
        assert result["feasible"]
        assert result["hard"] == {"low": True, "high": True}
        values = named_metrics(result, definition)
        assert values["low"]["value"] == -18
        assert values["high"]["value"] == -12
        assert values["low"]["band_ghz"] == [5, 6]
        assert values["low"]["samples"] == 2
        definition["metrics"].reverse()
    definition["metrics"][0]["band_ghz"] = [5.1, 5.9]
    result = evaluate(archive, definition)
    assert not result["feasible"]
    assert named_metrics(result, definition)["low"]["value"] is None
    assert result["hard"] == {"low": False, "high": True}


def fake_app():
    props = {"Type": "Infinite Sphere", "CS Definition": "Theta-Phi", "Coordinate System": "FixtureCS"}
    sphere = SimpleNamespace(GetPropValue=props.get)
    radiation = SimpleNamespace(GetChildNames=lambda: ["Range"], GetChildObject=lambda name: sphere)
    app = Mock()
    app.odesign.GetChildObject.return_value = radiation
    app.available_variations.nominal_values = {"length": "1mm"}

    def data(**args):
        freq = float(args["variations"]["Freq"][0].removesuffix("GHz"))
        rows = [[1, freq * 1e9, math.radians(phi), math.radians(theta), -theta / 10]
                for theta in [0, 90, 180] for phi in [0, 90, 180, 270, 360]]
        return SimpleNamespace(variations=[{"length": 1}], expressions=[QUANTITY],
                               intrinsics={"Freq": [], "Phi": [], "Theta": []},
                               units_sweeps={"Freq": "Hz", "Phi": "rad", "Theta": "rad"},
                               full_matrix_real_imag=({QUANTITY: rows}, {}))
    app.post.get_solution_data.side_effect = data
    return app


def test_native_grid_is_bound_to_exported_solution_and_csv(tmp_path):
    app = fake_app()
    receipt = export_realized_gain_grid(app, "Setup : Sweep", [5, 8], tmp_path, "run42")
    path = Path(receipt["path"])
    meta = json.loads(Path(receipt["metadata_path"]).read_text())
    assert meta["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert (meta["source"], meta["quantity"], meta["run_id"]) == ("MEASURED", QUANTITY, "run42")
    assert (meta["solution"], meta["sphere_name"], meta["coordinate_system"]) == (
        "Setup : Sweep", "Range", "FixtureCS")
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 24
    assert [float(x[QUANTITY + " []"]) for x in rows if float(x["Theta [deg]"]) == 180] == [-18] * 8
    for call in app.post.get_solution_data.call_args_list:
        assert call.kwargs["context"] == "Range"
        assert call.kwargs["setup_sweep_name"] == "Setup : Sweep"
        assert call.kwargs["expressions"] == QUANTITY


@pytest.mark.parametrize("problem", ["wrong_freq", "hole", "seam", "nan", "multi_variation", "quantity", "sphere"])
def test_invalid_grids_cannot_publish_measured_metadata(tmp_path, problem):
    app = fake_app()
    data = app.post.get_solution_data(variations={"Freq": ["5GHz"]})
    values = data.full_matrix_real_imag[0][QUANTITY]
    if problem == "wrong_freq":
        values[0][1] *= 2
    elif problem == "hole":
        values.pop(1)
    elif problem == "seam":
        values[4][-1] += 1
    elif problem == "nan":
        values[0][-1] = float("nan")
    elif problem == "multi_variation":
        data.variations.append({"length": 2})
    elif problem == "quantity":
        data.expressions = ["dB(GainTotal)"]
    else:
        app.odesign.GetChildObject.return_value.GetChildNames = lambda: ["One", "Two"]
    app.post.get_solution_data.side_effect = None
    app.post.get_solution_data.return_value = data
    with pytest.raises(ValueError):
        export_realized_gain_grid(app, "Setup : Sweep", [5], tmp_path, "run42")
    assert list(tmp_path.iterdir()) == []


def test_campaign_routes_coverage_and_records_scoped_measurements(tmp_path):
    definition = spec()
    definition["evaluation"].update(include_realized_gain_grid=True, realized_gain_sphere="Range")
    definition["execution_policy"]["require_convergence"] = False
    app = fake_app()
    adapter = object.__new__(GuardedAdapter)
    adapter.project_name = "P"
    adapter.design_name = "D"
    adapter.setup_name = "Setup1"
    adapter.sweep_name = "Sweep1"
    adapter.farfield_setup = None
    adapter.finalize = lambda: {"saved": True, "solution_data_complete": True}
    adapter.export_touchstone = lambda path: {"path": artifacts(path.parent)[0].as_posix()}

    def worker(command, args):
        assert command == "export_farfield_report"
        assert args["realized_gain_run_id"] == "current"
        assert args["realized_gain_sphere"] == "Range"
        app.post.create_report.return_value.name = "NominalCut"
        app.post.export_report_to_csv.side_effect = lambda folder, name: str(artifacts(Path(folder))[1])
        return PyAedtBackend._export_farfield_report(None, app, AedtTarget("port", 50051), args)

    adapter._call = worker
    with Store(tmp_path / "campaign.sqlite") as store:
        store.add_run("current", "antenna", 1, {}, status="SOLVED")
        runner = CampaignRunner(store=store, adapter=adapter, spec=definition, run_id="current",
                                artifact_dir=tmp_path / "artifacts", frequencies=[5., 8.])
        assert runner._finish() == "COMPLETED", runner.stage_log
        stored = store.get_run("current")
        assert stored["metrics"]["low"]["value"] == -18
        assert stored["metrics"]["high"]["value"] == -12
        assert stored["metrics"]["low"]["passed"] == 1
        receipt = runner.stage_log[-1]["artifacts"]["realized_gain_grid"]
        assert Path(receipt["metadata_path"]).is_file()
        assert json.loads(Path(receipt["metadata_path"]).read_text())["solution"] == "Setup1 : Sweep1"


def test_installed_pyaedt_solution_matrix_with_design_variable(tmp_path):
    from ansys.aedt.core.visualization.post.solution_data import SolutionData

    native = Mock()
    native.GetDataExpressions.return_value = [QUANTITY]
    # PyAEDT reverses the native sweep ordering when constructing its matrix.
    native.GetSweepNames.return_value = ["Theta", "Phi", "Freq"]
    native.GetDesignVariableNames.return_value = ["length"]
    native.GetDesignVariableValue.return_value = 2.4
    native.GetDesignVariableUnits.return_value = "mm"
    sweeps = {"Freq": [6000], "Theta": [0, 90, 180], "Phi": [0, 90, 180, 270, 360]}
    native.GetSweepValues.side_effect = lambda axis, _: sweeps[axis]
    native.GetSweepUnits.side_effect = {"Freq": "MHz", "Theta": "deg", "Phi": "deg"}.get
    native.GetRealDataValues.return_value = [-28, -2, -28] * 5
    native.IsDataComplex.return_value = False
    native.GetDataUnits.return_value = "dB"
    data = SolutionData([native])
    app = fake_app()
    app.post.get_solution_data.side_effect = None
    app.post.get_solution_data.return_value = data
    receipt = export_realized_gain_grid(app, "Setup : LastAdaptive", [6], tmp_path, "r6")
    with Path(receipt["path"]).open(newline="") as stream:
        table = list(csv.DictReader(stream))
    assert len(table) == 12
    assert [float(row[QUANTITY + " []"]) for row in table if float(row["Theta [deg]"]) == 90] == [-2] * 4


def test_export_settings_require_boolean_and_sphere_name():
    definition = spec()
    definition["evaluation"].update(include_realized_gain_grid="true", realized_gain_sphere="")
    assert len(validate_spec(definition)) == 2
