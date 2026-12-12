"""Declarative exports from one HFSS snapshot. No script or method-name dispatch."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Callable, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from aedt_guard.field_snapshot import ensure_local_path


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1, str_strip_whitespace=True,
                              allow_inf_nan=False)


class DesignExport(_Spec):
    kind: Literal["variables", "config", "preview", "model_image"]


class GeometryExport(_Spec):
    kind: Literal["step", "sat"]
    objects: list[str] | None = Field(default=None, min_length=1)


class FieldPlotExport(_Spec):
    kind: Literal["field_plot", "field_image"]
    plot_name: str


class NamedReportExport(_Spec):
    kind: Literal["report_data", "report_image"]
    report_name: str


class SolutionExport(_Spec):
    kind: Literal["solution_data"]
    expressions: list[str] = Field(min_length=1, max_length=128)
    solution: str
    report_category: str | None = None
    primary_sweep_variable: str | None = None
    variations: dict[str, list[str]] | None = None
    context: str | None = None
    domain: Literal["Sweep", "Time"] = "Sweep"


class SetupExport(_Spec):
    kind: Literal["profile", "convergence", "mesh"]
    setup_name: str


class ParametricExport(_Spec):
    kind: Literal["parametric"]
    sweep_name: str


class NetworkExport(_Spec):
    kind: Literal["touchstone"]
    setup_name: str
    sweep_name: str


class FarFieldExport(_Spec):
    kind: Literal["farfield"]
    setup_name: str
    sweep_name: str = "LastAdaptive"
    frequencies_ghz: list[Annotated[float, Field(gt=0)]] | None = Field(default=None, min_length=1, max_length=64)
    cuts: list[Literal["theta_phi0", "theta_phi90", "phi_theta90", "sphere_grid"]] = Field(
        default_factory=lambda: ["theta_phi0", "phi_theta90"], min_length=1, max_length=4)
    include_directivity: bool = False
    realized_gain_run_id: str | None = None
    realized_gain_sphere: str | None = None

    @model_validator(mode="after")
    def check_grid(self):
        if self.realized_gain_run_id and not self.frequencies_ghz:
            raise ValueError("Specify saved frequencies for the realized gain grid")
        if len(set(self.cuts)) != len(self.cuts):
            raise ValueError("Specify each cut once")
        freqs = self.frequencies_ghz or []
        if len(freqs) != len(set(freqs)):
            raise ValueError("Specify each frequency once")
        return self


SavedExport = Annotated[Union[
    DesignExport, GeometryExport, FieldPlotExport, NamedReportExport, SolutionExport,
    SetupExport, ParametricExport, NetworkExport, FarFieldExport,
], Field(discriminator="kind")]
ExportBatch = Annotated[list[SavedExport], Field(min_length=1, max_length=32)]
_BATCH = TypeAdapter(ExportBatch)


def parse_batch(exports) -> list:
    return _BATCH.validate_python(exports)


def needs_results(batch: list) -> bool:
    return any(not isinstance(item, (DesignExport, GeometryExport)) for item in batch)


def _export_one(app, out: Path, item) -> dict:
    options = item.model_dump(exclude={"kind"}, exclude_none=True)
    if isinstance(item, (DesignExport, GeometryExport, FieldPlotExport)):
        from aedt_guard.design_exports import export_design_artifact
        return export_design_artifact(app, output_dir=out, kind=item.kind, **options)
    if item.kind in ("report_data", "solution_data"):
        from aedt_guard.report_data import export_report_data
        return export_report_data(app, output_dir=out, **options)
    if item.kind == "report_image":
        reports = app.odesign.GetModule("ReportSetup")
        if item.report_name not in (reports.GetAllReportNames() or []):
            raise ValueError("Select an existing saved report by its exact name")
        path = out / "report.jpg"
        result = reports.ExportImageToFile(item.report_name, str(path), 1920, 1080)
    elif item.kind == "parametric":
        path = out / "parametric.csv"
        result = app.export_parametric_results(sweep=item.sweep_name, output_file=str(path), export_units=True)
    elif isinstance(item, SetupExport):
        if item.setup_name not in app.get_setups():
            raise ValueError(f"Unknown setup {item.setup_name}")
        if item.kind == "profile":
            method, filename = app.export_profile, "profile.prof"
        elif item.kind == "convergence":
            method, filename = app.export_convergence, "convergence.conv"
        else:
            method, filename = app.export_mesh_stats, "mesh.ms"
        path = out / filename
        result = method(setup=item.setup_name, output_file=str(path))
    else:
        solution = f"{item.setup_name} : {item.sweep_name}"
        if solution not in (app.existing_analysis_sweeps or []):
            raise ValueError(f"Select an existing HFSS solution, got {solution!r}")
        if item.kind == "farfield":
            from aedt_guard.solution_cuts import export_solution_cuts
            return export_solution_cuts(app, output_dir=out, **options)
        if not isinstance(item, NetworkExport):
            raise ValueError("Unknown export kind")
        ports = len(app.excitation_names)
        if not ports:
            raise ValueError("Touchstone export needs a port")
        path = out / f"network.s{ports}p"
        result = app.export_touchstone(setup=item.setup_name, sweep=item.sweep_name, output_file=str(path))
        if not result or not path.is_file():
            raise ValueError("Missing Touchstone data")
        from pyaedt_capabilities import _count_touchstone_rows
        if not _count_touchstone_rows(path):
            raise ValueError("Empty Touchstone data")
    if result is False:
        raise ValueError(f"HFSS rejected the {item.kind} export")
    return {"files": [str(path)]}


def export_batch(app, *, output_dir: Path, batch: list, provenance: dict,
                 before_manifest: Callable[[], None]) -> dict:
    """Only publish a receipt after all files and the original source have been checked."""
    outputs = []
    digests = {}
    for index, item in enumerate(batch, 1):
        directory = output_dir / f"{index:02d}-{item.kind}"
        directory.mkdir()
        try:
            result = _export_one(app, directory, item)
            if not result.get("files"):
                raise ValueError("No files produced")
            for filename in result["files"]:
                path = ensure_local_path(Path(filename))
                if path.parent != directory or not path.is_file() or not path.stat().st_size:
                    raise ValueError(f"Expected a nonempty export in {directory}")
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                relative = path.relative_to(output_dir).as_posix()
                if relative in digests:
                    raise ValueError(f"Duplicate output {relative}")
                digests[relative] = digest.hexdigest()
            outputs.append({**result, "request": item.model_dump(exclude_none=True)})
        except Exception as exc:
            raise ValueError(f"Export {index} ({item.kind}) failed: {exc}") from exc
    before_manifest()
    receipt = {**provenance, "new_solve": False,
               "outputs": outputs, "files_sha256": digests}
    encoded = json.dumps(receipt, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    manifest = output_dir / "exports.json"
    from aedt_guard.saved_fields import _publish
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=output_dir) as stage:
        path = Path(stage) / "exports.json"
        path.write_bytes(encoded)
        _publish(path, manifest)
    return {"manifest": str(manifest), "manifest_sha256": hashlib.sha256(encoded).hexdigest(),
            "file_count": len(digests), "new_solve": False,
            "exports": [{"kind": item["request"]["kind"], "files": item["files"]} for item in outputs]}
