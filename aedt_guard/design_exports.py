"""Fixed, non-solving HFSS exports from a verified project snapshot."""
from __future__ import annotations

import json
from pathlib import Path

from aedt_guard.field_snapshot import ensure_local_path


_FILENAMES = {
    "step": "model.step",
    "sat": "model.sat",
    "variables": "variables.csv",
    "preview": "preview.jpg",
    "config": "config.json",
    "model_image": "model.jpg",
    "field_plot": "field.aedtplt",
    "field_image": "field.jpg",
}


def _existing_plot(app, name: str | None) -> str:
    if (not isinstance(name, str) or not name.strip() or "," in name
            or name.casefold() in {"all", "none"} or name not in app.post.field_plots):
        raise ValueError("Select one existing saved field plot by its exact plot_name")
    return name


def export_hfss_image(
    app, path: Path, *, width: int, height: int, plot_name: str | None = None,
) -> None:
    """Render a model or one named field plot without inserting any geometry."""
    # PyAEDT 1.10 export_model_picture creates and deletes a dummy sphere to
    # change editor focus in graphical mode. Use its native image call directly.
    field = "none" if plot_name is None else _existing_plot(app, plot_name)
    options = [
        "NAME:SaveImageParams", "ShowAxis:=", "True", "ShowGrid:=", "True",
        "ShowRuler:=", "True", "ShowRegion:=", "Default", "Selections:=", "",
        "FieldPlotSelections:=", field, "Orientation:=", "isometric",
    ]
    result = app.modeler.oeditor.ExportModelImageToFile(str(path), width, height, options)
    if result is False or not path.is_file() or not path.stat().st_size:
        raise RuntimeError("HFSS failed to render the requested image")


def export_design_artifact(
    app, *, output_dir: Path, kind: str, objects: list[str] | None = None,
    plot_name: str | None = None,
) -> dict:
    """Export a single design artifact into the caller's fresh output directory."""
    if not isinstance(kind, str) or kind not in _FILENAMES:
        raise ValueError(f"Unknown design export kind. Choose from {', '.join(_FILENAMES)}")
    if objects is not None:
        if (kind not in {"step", "sat"} or not isinstance(objects, list) or not objects
                or any(not isinstance(obj, str) or not obj.strip() or "," in obj for obj in objects)
                or len(set(objects)) != len(objects) or not set(objects).issubset(app.modeler.object_names)):
            raise ValueError("objects must be distinct existing CAD object names for step or sat")
    if kind in {"field_plot", "field_image"}:
        if plot_name is None:
            raise ValueError("Provide the name of an existing saved field plot as plot_name")
    elif plot_name is not None:
        raise ValueError("plot_name is only available for field_plot and field_image")

    out = ensure_local_path(Path(output_dir))
    if not out.is_dir() or any(out.iterdir()):
        raise ValueError("Design export needs an empty output directory")
    path = out / _FILENAMES[kind]
    if kind in {"step", "sat"}:
        result = app.export_3d_model(
            file_name=path.stem, file_path=str(out), file_format=path.suffix,
            assignment_to_export=objects,
        )
    elif kind == "variables":
        result = app.export_variables_to_csv(output_file=str(path))
    elif kind == "preview":
        result = app.export_design_preview_to_jpg(output_file=str(path))
    elif kind == "config":
        result = app.configurations.export_config(config_file=str(path), overwrite=False)
    elif kind == "field_plot":
        result = app.post.export_field_plot(
            plot_name=_existing_plot(app, plot_name), output_dir=str(out),
            file_name=path.stem, file_format=path.suffix[1:],
        )
    else:
        export_hfss_image(app, path, width=1920, height=1080, plot_name=plot_name)
        result = True

    if not result or not path.is_file() or ensure_local_path(path) != path or not path.stat().st_size:
        raise RuntimeError(f"HFSS did not export {path.name}. Check saved data and plot availability.")
    if kind == "config":
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or not data:
            raise ValueError("Missing or invalid HFSS configuration")
    if path.suffix == ".jpg":
        with path.open("rb") as stream:
            if stream.read(3) != b"\xff\xd8\xff":
                raise ValueError(f"Invalid JPEG in {path.name}")
    return {"files": [str(path)], "kind": kind, "objects": objects, "plot_name": plot_name}
