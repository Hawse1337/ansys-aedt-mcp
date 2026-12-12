"""Read HFSS cuts without creating, deleting or saving any AEDT report."""
from __future__ import annotations

import csv
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .coverage_export import export_realized_gain_grid
from .field_snapshot import ensure_local_path
from .report_data import export_report_data
from .saved_fields import _publish


_CUTS = {
    "theta_phi0": ("Theta", "Phi", 0),
    "theta_phi90": ("Theta", "Phi", 90),
    "phi_theta90": ("Phi", "Theta", 90),
    "sphere_grid": ("Theta", "Phi", None),
}
_GAIN = "dB(GainTotal)"
_DIRECTIVITY = "dB(DirectivityTotal)"


def _sphere_name(app, requested):
    radiation = app.odesign.GetChildObject("Radiation")
    names = [str(n) for n in radiation.GetChildNames()
             if radiation.GetChildObject(n).GetPropValue("Type") == "Infinite Sphere"]
    if requested is None:
        if "InfiniteSphere" in names:
            return "InfiniteSphere"
        if len(names) == 1:
            return names[0]
    if requested not in names:
        raise ValueError(f"Select an existing infinite sphere from {names}")
    return requested


def _axis(header, name):
    scales = ({"hz": 1e-9, "khz": 1e-6, "mhz": 1e-3, "ghz": 1.0, "thz": 1e3}
              if name == "Freq" else {"deg": 1.0, "rad": 180 / math.pi})
    matches = [(i, s) for i, col in enumerate(header) for unit, s in scales.items()
               if col.casefold() == f"{name} [{unit}]".casefold()]
    if len(matches) != 1:
        raise ValueError(f"Missing or ambiguous {name} axis or units in the far-field table")
    return matches[0]


def _table(path, expressions, frequency, fixed_angle):
    """Validate all samples and separate frequencies returned by an 'All' query."""
    groups = {}
    with path.open(encoding="utf-8", newline="") as src:
        reader = csv.reader(src)
        header = next(reader)
        axes = [_axis(header, name) for name in ("Freq", "Theta", "Phi")]
        columns = [next(i for i, col in enumerate(header)
                        if col.split(" [", 1)[0] == f"{expr} (Real)") for expr in expressions]
        for row in reader:
            freq, theta, phi = (float(row[i]) * scale for i, scale in axes)
            if not all(math.isfinite(x) for x in (freq, theta, phi)) or freq <= 0 or (
                    frequency is not None and not math.isclose(freq, frequency, abs_tol=1e-9, rel_tol=1e-10)):
                raise ValueError("Wrong or invalid frequency in far-field result")
            if fixed_angle and abs(math.remainder(
                    (theta if fixed_angle[0] == "Theta" else phi) - fixed_angle[1], 360)) > 1e-6:
                raise ValueError("Wrong angle in far-field result")
            groups.setdefault(frequency or freq, []).append((theta, phi, [row[i] for i in columns]))
    return groups


def _label(freq):
    return str(float(freq)).removesuffix(".0") + "GHz"


def export_solution_cuts(
    app, *, output_dir: Path, setup_name: str, sweep_name: str = "LastAdaptive",
    cuts: list[str], frequencies_ghz: list[float] | None = None,
    include_directivity: bool = False, realized_gain_run_id: str | None = None,
    realized_gain_sphere: str | None = None,
) -> dict:
    """Return one signed-dB CSV per requested frequency, cut and quantity."""
    if not cuts or any(c not in _CUTS for c in cuts) or len(set(cuts)) != len(cuts):
        raise ValueError("Choose distinct supported far-field cuts")
    if frequencies_ghz is not None and (not frequencies_ghz or any(
            type(f) not in (int, float) or not math.isfinite(f) or f <= 0 for f in frequencies_ghz)
            or len(set(frequencies_ghz)) != len(frequencies_ghz)):
        raise ValueError("Frequencies must be distinct finite positive GHz values")
    if realized_gain_run_id is not None and not frequencies_ghz:
        raise ValueError("A realized-gain grid requires explicit frequencies")
    solution = f"{setup_name} : {sweep_name}"
    if solution not in (app.existing_analysis_sweeps or []):
        raise ValueError(f"Unknown HFSS solution {solution!r}")
    sphere = _sphere_name(app, realized_gain_sphere)
    nominal = getattr(getattr(app, "available_variations", None), "nominal_values", {}) or {}
    expressions = [_GAIN, _DIRECTIVITY] if include_directivity else [_GAIN]
    out = ensure_local_path(Path(output_dir))
    result = {"solution": solution, "sphere_name": sphere, "cuts": {}, "files": [], "new_solve": False}
    with TemporaryDirectory(dir=out) as folder:
        stage = Path(folder)
        for frequency in frequencies_ghz or [None]:
            for cut in cuts:
                sweep, other, angle = _CUTS[cut]
                selection = {k: [str(v)] for k, v in nominal.items()}
                selection.update({"Freq": [_label(frequency) if frequency else "All"], sweep: ["All"],
                                  other: [f"{angle}deg" if angle is not None else "All"]})
                with TemporaryDirectory(dir=stage) as query:
                    data = export_report_data(
                        app, output_dir=Path(query), expressions=expressions, solution=solution,
                        primary_sweep_variable=sweep, report_category="Far Fields",
                        context=sphere, variations=selection,
                    )
                    groups = _table(Path(data["files"][0]), expressions, frequency,
                                    (other, angle) if angle is not None else None)
                for freq, rows in groups.items():
                    key = f"{cut}@{_label(freq)}" if frequency or len(groups) > 1 else cut
                    entry = {"frequency_ghz": freq, "non_empty": True, "exists": True,
                             "report_name": None}
                    for i, quantity in enumerate(expressions):
                        path = stage / (key + (".csv" if not i else "-directivity.csv"))
                        with path.open("x", encoding="utf-8", newline="") as dst:
                            writer = csv.writer(dst)
                            writer.writerow(["Freq [GHz]", f"{other} [deg]", f"{sweep} [deg]", quantity + " []"])
                            for theta, phi, values in rows:
                                angles = (phi, theta) if sweep == "Theta" else (theta, phi)
                                writer.writerow([freq, *angles, values[i]])
                        prefix = "directivity_" if i else ""
                        entry[prefix + "path"] = str(out / path.name)
                        entry[prefix + "rows"] = len(rows)
                    result["cuts"][key] = entry
        if realized_gain_run_id is not None:
            grid = export_realized_gain_grid(app, solution, frequencies_ghz, stage, realized_gain_run_id, sphere)
            for key in ("path", "metadata_path"):
                grid[key] = str(out / Path(grid[key]).name)
            result["realized_gain_grid"] = grid
        files = sorted(stage.iterdir())
        if not files or any(os.path.lexists(out / p.name) for p in files):
            raise ValueError("Missing or pre-existing far-field output")
        for path in files:
            _publish(path, out / path.name)
            result["files"].append(str(out / path.name))
    return result
