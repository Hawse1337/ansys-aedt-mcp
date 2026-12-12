"""Verify fixed file names and read-only design APIs without starting AEDT."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard.design_exports import export_design_artifact, export_hfss_image


JPEG = b"\xff\xd8\xffimage\xff\xd9"


class Design:
    """Only these export methods exist. Edits and analysis calls fail the test."""

    def __init__(self):
        self.modeler = SimpleNamespace(object_names=["Feed", "Lens"], oeditor=self)
        self.post = self.configurations = self
        self.field_plots = {"Mag_E1": object(), "Mesh1": object()}
        self.calls = []

    def export_3d_model(self, *, file_name, file_path, file_format, assignment_to_export):
        self.calls.append(("cad", assignment_to_export))
        (Path(file_path) / (file_name + file_format)).write_bytes(b"geometry")
        return True

    def export_variables_to_csv(self, *, output_file):
        self.calls.append("variables")
        Path(output_file).write_bytes(b"Name,Value\nwidth,1mm\n")
        return True

    def export_design_preview_to_jpg(self, *, output_file):
        self.calls.append("preview")
        Path(output_file).write_bytes(JPEG)
        return True

    def export_config(self, *, config_file, overwrite):
        assert not overwrite
        self.calls.append("config")
        Path(config_file).write_bytes(b'{"general":{"model_units":"mm"}}')
        return config_file

    def export_field_plot(self, *, plot_name, output_dir, file_name, file_format):
        self.calls.append(("plot", plot_name))
        out = Path(output_dir) / (file_name + "." + file_format)
        out.write_bytes(b"FieldPlot")
        return out

    def ExportModelImageToFile(self, path, width, height, options):
        assert options[0] == "NAME:SaveImageParams"
        self.calls.append(("image", width, height, options[options.index("FieldPlotSelections:=") + 1]))
        Path(path).write_bytes(JPEG)


@pytest.mark.parametrize(("kind", "args", "filename", "expected"), [
    ("step", {"objects": ["Lens", "Feed"]}, "model.step", ("cad", ["Lens", "Feed"])),
    ("sat", {}, "model.sat", ("cad", None)),
    ("variables", {}, "variables.csv", "variables"),
    ("config", {}, "config.json", "config"),
    ("preview", {}, "preview.jpg", "preview"),
    ("model_image", {}, "model.jpg", ("image", 1920, 1080, "none")),
    ("field_image", {"plot_name": "Mesh1"}, "field.jpg", ("image", 1920, 1080, "Mesh1")),
    ("field_plot", {"plot_name": "Mag_E1"}, "field.aedtplt", ("plot", "Mag_E1")),
])
def test_fixed_export_files(tmp_path, kind, args, filename, expected):
    app = Design()
    result = export_design_artifact(app, kind=kind, output_dir=tmp_path, **args)
    assert app.calls == [expected]
    assert result["files"] == [str(tmp_path / filename)]
    assert list(tmp_path.iterdir()) == [tmp_path / filename]


@pytest.mark.parametrize(("kind", "args"), [
    ("analyze", {}), ("../step", {}), ("step", {"objects": []}),
    ("step", {"objects": ["Feed,Other"]}), ("sat", {"objects": ["Missing"]}),
    ("sat", {"objects": ["Feed", "Feed"]}), ("variables", {"objects": ["Lens"]}),
    ("config", {"plot_name": "Mag_E1"}), ("field_image", {}), ("field_plot", {}),
    ("field_plot", {"plot_name": "Missing"}), ("field_image", {"plot_name": "all"}),
    ("field_image", {"plot_name": "Mag_E1,Mesh1"}),
])
def test_bad_request_writes_nothing(tmp_path, kind, args):
    app = Design()
    with pytest.raises(ValueError):
        export_design_artifact(app, kind=kind, output_dir=tmp_path, **args)
    assert not app.calls and not list(tmp_path.iterdir())


def test_plot_name_never_controls_output_path(tmp_path):
    app = Design()
    out = tmp_path / "out"
    out.mkdir()
    app.field_plots["../outside"] = object()
    result = export_design_artifact(app, kind="field_plot", plot_name="../outside", output_dir=out)
    assert result["files"] == [str(out / "field.aedtplt")]
    assert not (tmp_path / "outside.aedtplt").exists()


def test_no_overwriting(tmp_path):
    app = Design()
    path = tmp_path / "config.json"
    path.write_bytes(b"user data")
    with pytest.raises(ValueError, match="empty output"):
        export_design_artifact(app, kind="config", output_dir=tmp_path)
    assert path.read_bytes() == b"user data" and not app.calls


@pytest.mark.parametrize(("data", "success"), [(None, True), (b"", True), (b"partial", False)])
def test_missing_empty_or_rejected_export(tmp_path, data, success):
    app = Design()

    def fail(*, output_file):
        if data is not None:
            Path(output_file).write_bytes(data)
        return success

    app.export_variables_to_csv = fail
    with pytest.raises(RuntimeError, match="did not export"):
        export_design_artifact(app, kind="variables", output_dir=tmp_path)


def test_bad_picture_or_config(tmp_path):
    app = Design()
    app.export_config = lambda **kw: Path(kw["config_file"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="configuration"):
        export_design_artifact(app, kind="config", output_dir=tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    app.export_design_preview_to_jpg = lambda **kw: Path(kw["output_file"]).write_bytes(b"error")
    with pytest.raises(ValueError, match="JPEG"):
        export_design_artifact(app, kind="preview", output_dir=other)


def test_direct_hfss_image_uses_requested_resolution_and_plot(tmp_path):
    app = Design()
    path = tmp_path / "screen.jpg"
    export_hfss_image(app, path, width=3840, height=2160, plot_name="Mag_E1")
    assert app.calls == [("image", 3840, 2160, "Mag_E1")]
    app.ExportModelImageToFile = lambda *args: False
    with pytest.raises(RuntimeError, match="failed to render"):
        export_hfss_image(app, path, width=3840, height=2160)
