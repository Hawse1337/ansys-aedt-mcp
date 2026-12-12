import hashlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard import saved_fields


SOLUTION = "Setup1 : Sweep1"
REQUEST = dict(solution=SOLUTION, frequencies_ghz=[5, 14.5], points_mm=[[0, 0, 1], [1.5, 2, -24]])


class Reporter:
    """FieldsReporter stub using the native HFSS 2023 R1 signed-scalar file layout."""

    def __init__(self):
        self.stack = []
        self.exports = []
        self.solution = SOLUTION
        self.transform = lambda text: text

    def CalcStack(self, command):
        assert command == "clear"
        self.stack.clear()

    def EnterQty(self, field):
        assert not self.stack
        self.stack.append(field)

    def CalcOp(self, command):
        self.stack.append(command)

    def ExportToFile(self, filename, point_file, solution, variation, options):
        field, part, op = self.stack
        assert solution == self.solution
        assert variation == ["Freq:=", Path(filename).name.split("-")[0], "Phase:=", "0deg"]
        assert options == ["NAME:ExportOption", "IncludePtInOutput:=", True, "RefCSName:=", "Global",
                           "PtInSI:=", False, "FieldInRefCS:=", True]
        self.exports.append((Path(filename).name, Path(point_file)))
        unit, *rows = Path(point_file).read_text(encoding="ascii").splitlines()
        assert unit == "Unit=mm"
        vector = "<Ex,Ey,Ez>" if field == "E" else "<Hx,Hy,Hz>"
        text = f'Unit: "mm" \nScalar data "{op}({part}({vector}))"\n'
        text += "".join(f"{row}  -6.2199688358575281e+02\n" for row in rows)
        Path(filename).write_text(self.transform(text), encoding="ascii")


@pytest.fixture
def app():
    reporter = Reporter()

    def module(name):
        assert name == "FieldsReporter"
        return reporter

    return SimpleNamespace(
        reporter=reporter, design_name="HFSSDesign1", existing_analysis_sweeps=[SOLUTION],
        modeler=SimpleNamespace(model_units="mm"), odesign=SimpleNamespace(GetModule=module),
    )


def test_native_channels_and_manifest(app, tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    checked = []

    def verify():
        assert not (tmp_path / "field-export.json").exists()
        checked.append(len(app.reporter.exports))

    result = saved_fields.export_saved_fields(
        app, output_dir=tmp_path, **REQUEST, before_manifest=verify,
        provenance={"source_manifest": "source-digest", "new_solve": True, "design": "stale"},
    )
    assert checked == [24]
    assert not app.reporter.stack
    assert result["file_count"] == 24 and result["npoints"] == 2 and result["new_solve"] is False
    manifest = Path(result["manifest"])
    assert manifest == tmp_path / "field-export.json"
    assert result["manifest_sha256"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    info = json.loads(manifest.read_bytes())
    assert info["solution"] == SOLUTION and info["source_manifest"] == "source-digest"
    assert info["design"] == app.design_name and info["new_solve"] is False
    assert (info["frame"], info["phase_deg"], info["coordinate_unit"]) == ("Global", 0, "mm")
    names = {f"{f}GHz-{field}{axis}-{part}.fld"
             for f in (5, 14.5) for field in "EH" for axis in "XYZ" for part in ("Real", "Imag")}
    assert info["fields_sha256"] == {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in names | {"points.pts"}
    }


def test_canonicalize_pts_before_native_call(app, tmp_path):
    source = tmp_path / "original.pts"
    source.write_text("Unit=mm\n\n  0  0 1\n 1.5D0 2 -24\n", encoding="utf-8-sig")
    out = tmp_path / "export"
    out.mkdir()
    request = saved_fields.validate_export_request(
        solution=SOLUTION, frequencies_ghz=[14], points_file=str(source), fields=["H"], components=["Y"],
    )
    assert "points_file" not in request and request["points_mm"] == REQUEST["points_mm"]
    source.write_text("changed", encoding="ascii")
    app.reporter.transform = lambda text: text.replace("e+02", "D+02")
    result = saved_fields.export_saved_fields(app, output_dir=out, **request)
    assert result["file_count"] == 2
    assert {name for name, _ in app.reporter.exports} == {"14GHz-HY-Real.fld", "14GHz-HY-Imag.fld"}
    assert all(path != source for _, path in app.reporter.exports)
    assert (out / "points.pts").read_text(encoding="ascii") == "Unit=mm\n0 0 1\n1.5 2 -24\n"
    assert source.read_text(encoding="ascii") == "changed"


@pytest.mark.parametrize("bad", [
    {"points_mm": None}, {"points_mm": []}, {"points_mm": [[1, 0]]}, {"points_file": "also.pts"},
    {"points_mm": [[0, 0, float("inf")]]}, {"points_mm": [[0, False, 2]]},
    {"solution": " "}, {"frequencies_ghz": [5, 5.0]}, {"frequencies_ghz": [float("nan")]},
    {"frequencies_ghz": [0]}, {"frequencies_ghz": list(range(1, 66))},
    {"fields": ["E", "E"]}, {"fields": ["../path"]}, {"components": []}, {"components": ["Y/.."]},
])
def test_reject_invalid_request(bad):
    with pytest.raises(ValueError):
        saved_fields.validate_export_request(**(REQUEST | bad))


def test_combined_output_limit(monkeypatch):
    monkeypatch.setattr(saved_fields, "MAX_SCALARS", 47)
    with pytest.raises(ValueError, match="scalar samples"):
        saved_fields.validate_export_request(**REQUEST)


def test_sweep_inventory_uses_saved_fields_in_project_units(app, tmp_path):
    sweep = SimpleNamespace(
        name="Sweep1", basis_frequencies=[5000, 6000, 7000, 8000, 10000, 14000, 16000, 17750, 18000],
        frequencies=[15000],  # An interpolated response does not imply a saved field.
    )
    app.setups = [SimpleNamespace(name="Setup1", sweeps=[sweep])]
    app.units = SimpleNamespace(frequency="MHz")
    with pytest.raises(ValueError, match=r"No saved fields.*15"):
        saved_fields.export_saved_fields(
            app, output_dir=tmp_path, **(REQUEST | {"frequencies_ghz": [5, 15]}),
        )
    assert not app.reporter.exports and not list(tmp_path.iterdir())
    result = saved_fields.export_saved_fields(
        app, output_dir=tmp_path, **(REQUEST | {"frequencies_ghz": [5, 17.75]}),
    )
    assert result["frequency_inventory_checked"] is True
    assert json.loads(Path(result["manifest"]).read_bytes())["frequency_inventory_checked"] is True


@pytest.mark.parametrize("kind", ["adaptive", "duplicate_name", "empty"])
def test_unavailable_or_ambiguous_inventory_is_not_claimed_as_verified(app, tmp_path, kind):
    solution = "Setup1 : LastAdaptive" if kind == "adaptive" else SOLUTION
    app.existing_analysis_sweeps = [solution]
    app.reporter.solution = solution
    sweep = SimpleNamespace(name="Sweep1", basis_frequencies=[] if kind == "empty" else [16])
    app.setups = [SimpleNamespace(name="Setup1", sweeps=[sweep])]
    if kind == "duplicate_name":
        app.setups.append(SimpleNamespace(name="Other", sweeps=[sweep]))
    app.units = SimpleNamespace(frequency="GHz")
    result = saved_fields.export_saved_fields(app, output_dir=tmp_path, **(REQUEST | {"solution": solution}))
    assert result["frequency_inventory_checked"] is False
    assert json.loads(Path(result["manifest"]).read_bytes())["frequency_inventory_checked"] is False


@pytest.mark.parametrize("name, contents", [
    ("wrong.txt", "Unit=mm\n0 0 1"), ("input.pts", "Unit=m\n0 0 1"), ("input.pts", "Unit=mm\n0 1"),
    ("input.pts", "Unit=mm\n0 nan 1"), ("input.pts", "Unit=mm\n1 2 3\n0 1 2 3"),
])
def test_reject_bad_pts(tmp_path, name, contents):
    path = tmp_path / name
    path.write_text(contents, encoding="ascii")
    with pytest.raises(ValueError):
        saved_fields.validate_export_request(solution=SOLUTION, frequencies_ghz=[5], points_file=str(path))


def test_reject_linked_pts(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text("Unit=mm\n0 1 2\n", encoding="ascii")
    pts = tmp_path / "points.pts"
    pts.hardlink_to(path)
    with pytest.raises(ValueError, match="link"):
        saved_fields.validate_export_request(solution=SOLUTION, frequencies_ghz=[5], points_file=str(pts))


def test_reject_pts_under_reparse_point(tmp_path, monkeypatch):
    pts = tmp_path / "points.pts"
    pts.write_text("Unit=mm\n0 1 2\n", encoding="ascii")
    original = Path.lstat

    def lstat(path):
        if path == tmp_path:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match="reparse"):
        saved_fields.validate_export_request(solution=SOLUTION, frequencies_ghz=[5], points_file=str(pts))


@pytest.mark.parametrize("which", ["design", "solution", "units", "occupied"])
def test_reject_unusable_context_before_export(app, tmp_path, which):
    if which == "design":
        app.design_name = ""
    elif which == "solution":
        app.existing_analysis_sweeps = ["other"]
    elif which == "units":
        app.modeler.model_units = "cm"
    else:
        (tmp_path / "points.pts").write_bytes(b"previous")
    with pytest.raises(ValueError):
        saved_fields.export_saved_fields(app, output_dir=tmp_path, **REQUEST)
    assert not app.reporter.exports
    if which == "occupied":
        assert (tmp_path / "points.pts").read_bytes() == b"previous"


@pytest.mark.parametrize("transform", [
    lambda text: text.replace('"mm"', '"m"'),
    lambda text: text.replace("Ex", "Hx"),
    lambda text: text.replace("ScalarX", "ScalarZ"),
    lambda text: text.replace("Imag", "Real"),
    lambda text: text.replace("1.5 2", "1.6 2"),
    lambda text: text.replace("1.5 2", "1.5 2 3"),
    lambda text: text.replace("-6.2199688358575281e+02", "NaN"),
    lambda text: "\n".join(text.splitlines()[:-1]),
])
def test_bad_native_file_never_publishes_manifest(app, tmp_path, transform):
    app.reporter.transform = transform
    with pytest.raises(ValueError):
        saved_fields.export_saved_fields(app, output_dir=tmp_path, **REQUEST)
    assert not app.reporter.stack and not list(tmp_path.iterdir())


def test_native_failure_clears_stack(app, tmp_path):
    app.reporter.ExportToFile = lambda *args: False
    with pytest.raises(RuntimeError, match="rejected"):
        saved_fields.export_saved_fields(app, output_dir=tmp_path, **REQUEST)
    assert not app.reporter.stack and not list(tmp_path.iterdir())


def test_source_changed_during_export(app, tmp_path):
    def reject():
        raise RuntimeError("source changed")

    with pytest.raises(RuntimeError, match="source changed"):
        saved_fields.export_saved_fields(app, output_dir=tmp_path, **REQUEST, before_manifest=reject)
    assert not list(tmp_path.iterdir())


def test_late_collision_cannot_replace_existing_file(app, tmp_path):
    unrelated = tmp_path / "5GHz-EX-Real.fld"
    with pytest.raises(FileExistsError):
        saved_fields.export_saved_fields(
            app, output_dir=tmp_path, **REQUEST, before_manifest=lambda: unrelated.write_bytes(b"other"),
        )
    assert unrelated.read_bytes() == b"other"
    assert not (tmp_path / "field-export.json").exists()
