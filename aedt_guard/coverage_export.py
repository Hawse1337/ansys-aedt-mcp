"""Export absolute native realized gain from one solved HFSS variation."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile

QUANTITY = "dB(RealizedGainTotal)"


def _sphere(design, requested):
    radiation = design.GetChildObject("Radiation")
    spheres = {}
    for name in radiation.GetChildNames():
        obj = radiation.GetChildObject(name)
        if obj.GetPropValue("Type") == "Infinite Sphere":
            spheres[str(name)] = obj
    if requested is None:
        if len(spheres) != 1:
            raise ValueError("realized_gain_sphere must select one of the design's infinite spheres")
        requested = next(iter(spheres))
    if requested not in spheres:
        raise ValueError(f"unknown realized_gain_sphere: {requested}")
    obj = spheres[requested]
    coordinate_system = obj.GetPropValue("Coordinate System")
    if obj.GetPropValue("CS Definition") != "Theta-Phi" or not isinstance(coordinate_system, str) or not coordinate_system.strip():
        raise ValueError("realized-gain export requires a recorded Theta-Phi coordinate system")
    return requested, coordinate_system


def _grid_rows(data, frequency):
    if not data or len(data.variations) != 1 or QUANTITY not in data.expressions:
        raise ValueError(f"missing a single native {QUANTITY} variation at {frequency} GHz")
    names = list(data.variations[0]) + list(data.intrinsics)
    axes = ("Freq", "Theta", "Phi")
    if any(names.count(axis) != 1 for axis in axes):
        raise ValueError("native solution lacks unambiguous frequency, theta and phi coordinates")
    indices = [names.index(axis) for axis in axes]
    scales = ({"hz": 1e-9, "khz": 1e-6, "mhz": 1e-3, "ghz": 1},
              {"deg": 1, "rad": 180 / math.pi}, {"deg": 1, "rad": 180 / math.pi})
    factors = [scale[str(data.units_sweeps[axis]).lower()] for axis, scale in zip(axes, scales)]
    cells = {}
    for row in data.full_matrix_real_imag[0][QUANTITY]:
        if len(row) != len(names) + 1:
            raise ValueError("unexpected native solution matrix layout")
        freq, theta, phi = (float(row[i]) * factor for i, factor in zip(indices, factors))
        gain = float(row[-1])  # dB already; a magnitude transform would erase the sign
        if not all(math.isfinite(x) for x in (freq, theta, phi, gain)) or not math.isclose(
                freq, frequency, abs_tol=1e-9, rel_tol=1e-10):
            raise ValueError("nonfinite or wrong-frequency realized-gain sample")
        theta = round(theta % 360, 7) % 360
        if theta > 180:
            theta, phi = 360 - theta, phi + 180
        key = (round(theta, 7), round(phi % 360, 7) % 360)
        if abs(cells.setdefault(key, gain) - gain) > 1e-6:
            raise ValueError("conflicting native gains at equivalent angles")
    thetas = sorted({t for t, _ in cells})
    phis = sorted({p for _, p in cells})
    if (len(thetas) < 3 or len(phis) < 3 or thetas[0] != 0 or thetas[-1] != 180
            or len(cells) != len(thetas) * len(phis)):
        raise ValueError("incomplete realized-gain sphere")
    # HFSS Theta-Phi setups use fixed increments. A missing entire azimuth
    # column (including at the periodic seam) must not look like a full grid.
    for axis in (thetas, phis + [phis[0] + 360]):
        steps = [b - a for a, b in zip(axis, axis[1:])]
        if max(steps) > median(steps) + 1e-5:
            raise ValueError("native realized-gain sphere has a gap in its angular samples")
    return [(frequency, theta, phi, cells[theta, phi]) for theta in thetas for phi in phis]


def _atomic_write(path, data):
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    pending = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def export_realized_gain_grid(app, solution, frequencies, out_dir, run_id, sphere_name=None):
    """Publish one native grid file and a byte-bound metadata sidecar per guard run."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("a guard run ID is required for realized-gain export")
    if not frequencies or any(f is None or not math.isfinite(f) or f <= 0 for f in frequencies):
        raise ValueError("specify positive solved frequencies for the realized-gain grid")
    sphere, coordinate_system = _sphere(app.odesign, sphere_name)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["Freq [GHz]", "Theta [deg]", "Phi [deg]", QUANTITY + " []"])
    nominal = app.available_variations.nominal_values
    for freq in sorted(set(frequencies)):
        data = app.post.get_solution_data(
            expressions=QUANTITY, setup_sweep_name=solution, primary_sweep_variable="Theta",
            report_category="Far Fields", context=sphere,
            variations={**nominal, "Freq": [f"{freq:.15g}GHz"], "Theta": ["All"], "Phi": ["All"]})
        writer.writerows(_grid_rows(data, freq))
    raw = stream.getvalue().encode("utf-8")
    path = Path(out_dir) / "realized_gain_grid.csv"
    metadata = {"quantity": QUANTITY, "source": "MEASURED", "normalized": False,
                "run_id": run_id, "solution": solution, "sphere_name": sphere,
                "coordinate_system": coordinate_system, "angle_definition": "Theta-Phi",
                "units": {"frequency": "GHz", "theta": "deg", "phi": "deg", "gain": "dBi"},
                "frequencies_ghz": sorted(set(frequencies)), "sha256": hashlib.sha256(raw).hexdigest()}
    sidecar = path.with_name(path.name + ".meta.json")
    _atomic_write(path, raw)
    _atomic_write(sidecar, json.dumps(metadata, indent=2, allow_nan=False).encode("utf-8"))
    return {"path": str(path), "metadata_path": str(sidecar), **metadata}
