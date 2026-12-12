"""Export signed Cartesian E/H samples from an existing HFSS solution."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
from collections.abc import Callable
from itertools import product
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from aedt_guard.field_snapshot import ensure_local_path


MAX_POINTS = 100_000
MAX_FREQUENCIES = 64
MAX_SCALARS = 12_000_000
_OPTIONS = ["NAME:ExportOption", "IncludePtInOutput:=", True, "RefCSName:=", "Global",
            "PtInSI:=", False, "FieldInRefCS:=", True]


def _finite(value) -> bool:
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _read_pts(filename: str) -> list:
    path = Path(filename)
    if path.suffix.lower() != ".pts":
        raise ValueError("points_file must be a .pts file")
    path = ensure_local_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
        raise ValueError("points_file must be a regular file of at most 16 MiB")
    points = []
    with path.open("rb") as src:
        opened = os.fstat(src.fileno())
        if (not os.path.samestat(info, opened) or opened.st_nlink != 1
                or opened.st_size != info.st_size):
            raise ValueError("points_file changed while opening it")
        if src.readline(256).decode("utf-8-sig").strip() != "Unit=mm":
            raise ValueError("points_file must begin with Unit=mm")
        while line := src.readline(1024):
            if len(line) == 1024 or src.tell() > info.st_size:
                raise ValueError("Oversized or modified .pts data")
            if not line.strip():
                continue
            row = line.split()
            if len(row) != 3 or len(points) >= MAX_POINTS:
                raise ValueError(f"Expected at most {MAX_POINTS} rows of three coordinates")
            points.append([float(word.replace(b"D", b"E")) for word in row])
        if src.tell() != info.st_size or os.fstat(src.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise ValueError("points_file changed while reading it")
    return points


def _selection(values, permitted, label):
    if values is None:
        return list(permitted)
    if (not isinstance(values, list) or not values or any(v not in permitted for v in values)
            or len(values) != len(set(values))):
        raise ValueError(f"{label} must be a nonempty selection of distinct values from {permitted}")
    return values


def _check_saved_frequencies(app, solution: str, frequencies: list[float]) -> bool:
    """Check a reliable .asol field inventory, not the interpolated S-parameter grid."""
    setup_name, _, sweep_name = (s.strip() for s in solution.partition(":"))
    if not sweep_name or sweep_name == "LastAdaptive":
        return False
    matches = [
        (setup.name, sweep)
        for setup in getattr(app, "setups", None) or []
        for sweep in getattr(setup, "sweeps", None) or []
        if sweep.name == sweep_name
    ]
    # PyAEDT 1.10 associates repeated sweep names with .asol blocks by order.
    # A missing block in another setup can give this sweep the wrong list.
    if len(matches) != 1 or matches[0][0] != setup_name:
        return False
    basis = getattr(matches[0][1], "basis_frequencies", None)
    if not basis:
        return False
    unit = getattr(getattr(app, "units", None), "frequency", None)
    scale = {"Hz": 1e-9, "kHz": 1e-6, "MHz": 1e-3, "GHz": 1, "THz": 1e3,
             "rps": 1e-9, "per_sec": 1e-9}.get(unit)
    if scale is None:
        raise ValueError(f"Unknown saved frequency unit: {unit}")
    saved = [float(f) * scale for f in basis]
    missing = [f for f in frequencies if not any(math.isclose(f, s, rel_tol=1e-12) for s in saved)]
    if missing:
        raise ValueError(f"No saved fields for {missing} GHz in {solution}. "
                         f"Available GHz (first 64): {saved[:64]}")
    return True


def _verify_channel(path, points, field, component, part):
    """Hash the actual bytes and validate the native header and each XYZ/scalar row."""
    path = ensure_local_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 32 * 1024 * 1024:
        raise ValueError(f"Invalid or oversized native field export: {path.name}")
    digest = hashlib.sha256()
    vector = ",".join(field + axis for axis in "xyz")
    expected = f'Scalar data "Scalar{component}({part}(<{vector}>))"'
    with path.open("rb") as src:
        unit, channel = src.readline(), src.readline()
        digest.update(unit)
        digest.update(channel)
        if unit.decode("utf-8-sig").strip() != 'Unit: "mm"' or channel.decode().strip() != expected:
            raise ValueError(f"Wrong native unit or component in {path.name}")
        count = 0
        for line in src:
            digest.update(line)
            if not line.strip():
                continue
            columns = line.replace(b"D", b"E").split()
            if count >= len(points) or len(columns) != 4:
                raise ValueError(f"Wrong native field shape in {path.name}")
            row = [float(word) for word in columns]
            if (not all(math.isfinite(value) for value in row)
                    or any(abs(row[i] - points[count][i]) > 1e-5 for i in range(3))):
                raise ValueError(f"Nonfinite sample or mismatched coordinates in {path.name}, point {count + 1}")
            count += 1
        if count != len(points):
            raise ValueError(f"Expected {len(points)} points in {path.name}, found {count}")
    return digest.hexdigest()


def _publish(source: Path, destination: Path) -> None:
    """Install a completed file without replacing a concurrent writer's output."""
    if os.name == "nt":
        # A Windows rename retains the private staging directory's ACL. Create
        # the file in the user's output directory so it inherits that ACL, then
        # publish with a no-replace rename after the stream has been closed.
        with source.open("rb") as stream:
            target = NamedTemporaryFile(dir=destination.parent, suffix=".partial", delete=False)
            pending = Path(target.name)
            try:
                with target:
                    shutil.copyfileobj(stream, target, 1024 * 1024)
                pending.rename(destination)
            except BaseException:
                pending.unlink(missing_ok=True)
                raise
    else:
        os.link(source, destination)
        source.unlink()


def validate_export_request(
    *, solution: str, frequencies_ghz: list[float],
    points_mm: list[list[float]] | None = None, points_file: str | None = None,
    fields: list[str] | None = None, components: list[str] | None = None,
) -> dict:
    """Validate before opening a snapshot and pass only numeric points to the native writer."""
    if not isinstance(solution, str) or not solution.strip():
        raise ValueError("Specify a nonempty solution name")
    if (points_mm is None) == (points_file is None):
        raise ValueError("Specify exactly one of points_mm or points_file")
    points = _read_pts(points_file) if points_file is not None else points_mm
    if (not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS
            or any(not isinstance(p, list) or len(p) != 3 or not all(_finite(v) for v in p) for p in points)):
        raise ValueError(f"Provide 1 to {MAX_POINTS} finite XYZ points in millimetres")
    if (not isinstance(frequencies_ghz, list) or not 1 <= len(frequencies_ghz) <= MAX_FREQUENCIES
            or any(not _finite(f) or not 1e-9 <= f <= 1e6 for f in frequencies_ghz)
            or len(set(frequencies_ghz)) != len(frequencies_ghz)):
        raise ValueError(f"Provide 1 to {MAX_FREQUENCIES} distinct frequencies in GHz (1 Hz to 1 PHz)")
    fields = _selection(fields, ("E", "H"), "fields")
    components = _selection(components, ("X", "Y", "Z"), "components")
    if len(points) * len(frequencies_ghz) * len(fields) * len(components) * 2 > MAX_SCALARS:
        raise ValueError(f"Export exceeds {MAX_SCALARS} scalar samples. Split the frequency or point list.")
    return dict(solution=solution, frequencies_ghz=frequencies_ghz, points_mm=points,
                fields=fields, components=components)


def export_saved_fields(
    app, *, output_dir: Path, solution: str, frequencies_ghz: list[float],
    points_mm: list[list[float]] | None = None, points_file: str | None = None,
    fields: list[str] | None = None, components: list[str] | None = None,
    provenance: dict | None = None, before_manifest: Callable[[], None] | None = None,
) -> dict:
    """Sample an already attached, idle HFSS design. Never run an analysis or save the project."""
    out = ensure_local_path(Path(output_dir))
    for existing in out.iterdir():
        if existing.name != "snapshot" or not ensure_local_path(existing).is_dir():
            raise ValueError("Field export requires a fresh output directory")
    request = validate_export_request(solution=solution, frequencies_ghz=frequencies_ghz,
                                      points_mm=points_mm, points_file=points_file,
                                      fields=fields, components=components)
    points, fields, components = request["points_mm"], request["fields"], request["components"]

    design = app.design_name
    if (not isinstance(design, str) or not design.strip()
            or solution not in (app.existing_analysis_sweeps or [])):
        raise ValueError("Select an existing solution in the requested HFSS design")
    if app.modeler.model_units != "mm":
        raise ValueError("Field sampling requires an HFSS model in mm")
    checked = _check_saved_frequencies(app, solution, frequencies_ghz)

    # Keep the native writer in a fresh directory. Only publish validated files
    # and publish the manifest last, so a failed export cannot appear complete.
    hashes = {}
    with TemporaryDirectory(prefix="native-", dir=out) as temporary:
        stage = Path(temporary)
        pts = stage / "points.pts"
        with pts.open("x", encoding="ascii") as stream:
            stream.write("Unit=mm\n")
            for point in points:
                stream.write(" ".join(f"{float(value):.17g}" for value in point) + "\n")
        hashes[pts.name] = hashlib.sha256(pts.read_bytes()).hexdigest()
        report = app.odesign.GetModule("FieldsReporter")
        for f, field, part, component in product(frequencies_ghz, fields, ("Real", "Imag"), components):
            frequency = str(float(f)).removesuffix(".0") + "GHz"
            variation = ["Freq:=", frequency, "Phase:=", "0deg"]
            path = stage / f"{frequency}-{field}{component}-{part}.fld"
            if os.path.lexists(path):
                raise FileExistsError(path)
            try:
                if (report.CalcStack("clear") is False or report.EnterQty(field) is False
                        or report.CalcOp(part) is False or report.CalcOp("Scalar" + component) is False
                        or report.ExportToFile(str(path), str(pts), solution, variation, list(_OPTIONS)) is False):
                    raise RuntimeError(f"HFSS rejected the saved field export for {path.name}")
            finally:
                if report.CalcStack("clear") is False:
                    raise RuntimeError("HFSS failed to clear the field calculator")
            hashes[path.name] = _verify_channel(path, points, field, component, part)
        if before_manifest is not None:
            before_manifest()
        metadata = {
            **(provenance or {}), "design": design, "solution": solution, "new_solve": False,
            "frequencies_ghz": frequencies_ghz, "fields": fields, "components": components,
            "frequency_inventory_checked": checked,
            "frame": "Global", "phase_deg": 0, "coordinate_unit": "mm", "npoints": len(points),
            "fields_sha256": hashes,
        }
        data = json.dumps(metadata, indent=2, allow_nan=False).encode("utf-8")
        manifest = out / "field-export.json"
        staged = stage / manifest.name
        with staged.open("xb") as file:
            file.write(data)
        for name in hashes:
            _publish(stage / name, out / name)
        _publish(staged, manifest)
    return {
        "manifest": str(manifest), "manifest_sha256": hashlib.sha256(data).hexdigest(),
        "file_count": len(hashes) - 1, "npoints": len(points), "new_solve": False,
        "solution": solution, "frequencies_ghz": frequencies_ghz, "frequency_inventory_checked": checked,
    }
