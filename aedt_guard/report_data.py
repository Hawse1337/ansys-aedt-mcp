"""Export an existing HFSS report or solution table from an isolated snapshot."""
from __future__ import annotations

import csv
import math
import os
from contextlib import nullcontext
from copy import copy, deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from .field_snapshot import ensure_local_path
from .saved_fields import _publish


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def validate_report_request(
    *, report_name: str | None = None, expressions: list[str] | None = None,
    solution: str | None = None, report_category: str | None = None,
    primary_sweep_variable: str | None = None, variations: dict[str, list[str]] | None = None,
    context: str | None = None, domain: str = "Sweep",
) -> dict:
    """Keep these two queries disjoint. Never derive paths or code from report labels."""
    if report_name is not None:
        if (not _text(report_name) or domain != "Sweep" or any(
                item is not None for item in
                (expressions, solution, report_category, primary_sweep_variable, variations, context))):
            raise ValueError("Supply report_name alone to export a saved report")
        return {"report_name": report_name}
    if not _text(solution) or domain not in ("Sweep", "Time"):
        raise ValueError("Supply an exact solution and a Sweep or Time domain")
    if (not isinstance(expressions, list) or not expressions or not all(map(_text, expressions))
            or len(set(expressions)) != len(expressions)):
        raise ValueError("Supply a nonempty list of distinct AEDT expressions")
    for option in (report_category, primary_sweep_variable, context):
        if option is not None and not _text(option):
            raise ValueError("Report category, primary sweep and context must be nonempty strings")
    if variations is not None and (not isinstance(variations, dict) or any(
            not _text(name) or not isinstance(values, list) or not values or not all(map(_text, values))
            for name, values in variations.items())):
        raise ValueError("variations must map names to nonempty lists of AEDT value strings")
    return dict(expressions=expressions, solution=solution, report_category=report_category,
                primary_sweep_variable=primary_sweep_variable, variations=variations,
                context=context, domain=domain)


def _read_table(path: Path, *, normalized: Path | None = None, traces: list[str] | None = None) -> int:
    """Count complete data rows, preserving native CSV bytes for saved reports."""
    if not path.is_file() or ensure_local_path(path) != path:
        raise ValueError("No CSV produced for the requested report")
    # Native report labels may use the Windows locale. Latin-1 permits lossless
    # inspection of ASCII delimiters without rewriting non-ASCII bytes.
    with path.open(encoding=None if normalized else "latin-1", newline="") as src:
        if not normalized and src.read(3) != "\xef\xbb\xbf":
            src.seek(0)
        reader = csv.reader(src, delimiter=";" if normalized else ",",
                            quotechar="|" if normalized else '"', strict=True)
        header = next(reader, [])
        if not header or not all(c.strip() for c in header):
            raise ValueError("Report CSV is missing its header")
        if traces:
            parts = [f"{trace} ({part})" for trace in traces for part in ("Real", "Imag")]
            if len(header) < len(parts) or any(
                    col != name and not col.startswith(name + " [")
                    for col, name in zip(header[-len(parts):], parts)):
                raise ValueError("Missing or incorrect complex columns in solution CSV")
        rows = 0
        with (normalized.open("x", encoding="utf-8", newline="") if normalized else nullcontext()) as out:
            if out:
                writer = csv.writer(out)
                writer.writerow(header)
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header) or not any(c.strip() for c in (row[1:] or row)):
                    raise ValueError("Incomplete report CSV row")
                if out:
                    if not all(math.isfinite(float(value)) for value in row):
                        raise ValueError("Non-finite solution data")
                    writer.writerow(row)
                rows += 1
    if not rows:
        raise ValueError("No data rows in report CSV")
    return rows


def export_report_data(
    app, *, output_dir: Path, report_name: str | None = None, expressions: list[str] | None = None,
    solution: str | None = None, report_category: str | None = None,
    primary_sweep_variable: str | None = None, variations: dict[str, list[str]] | None = None,
    context: str | None = None, domain: str = "Sweep",
) -> dict:
    """Read existing data without creating a plot, saving the project or starting a solve."""
    request = validate_report_request(
        report_name=report_name, expressions=expressions, solution=solution, report_category=report_category,
        primary_sweep_variable=primary_sweep_variable, variations=variations, context=context, domain=domain,
    )
    out = ensure_local_path(Path(output_dir))
    destination = out / ("report.csv" if report_name is not None else "solution.csv")
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    with TemporaryDirectory(prefix="report-", dir=out) as tmp:
        path = Path(tmp) / destination.name
        if report_name is not None:
            reporter = app.odesign.GetModule("ReportSetup")
            names = reporter.GetAllReportNames() or []
            if report_name not in ([names] if isinstance(names, str) else names):
                raise ValueError(f"No saved report named {report_name!r}")
            if reporter.ExportToFile(report_name, str(path), False) is False:
                raise ValueError("AEDT refused to export the saved report")
            rows = _read_table(path)
        else:
            if solution not in (app.existing_analysis_sweeps or []):
                raise ValueError(f"Unknown HFSS solution {solution!r}")
            # PyAEDT adds intrinsics to variations in place. Keep the requested
            # selection unchanged in the receipt.
            params = deepcopy(request)
            params["setup_sweep_name"] = params.pop("solution")
            data = app.post.get_solution_data(**params)
            if not data or not data.expressions or set(data.expressions) != set(expressions):
                raise ValueError("Requested expressions unavailable for this solution and selection")
            if primary_sweep_variable and data.primary_sweep != primary_sweep_variable:
                raise ValueError(f"Requested primary sweep unavailable: {primary_sweep_variable}")
            # In PyAEDT 1.10.0 is_real_only returns True for nonzero imaginary
            # data, which drops the imaginary column. Use a private export view
            # with both columns for every trace, including real-valued traces.
            view = copy(data)
            view.is_real_only = lambda expression: False
            raw = Path(tmp) / "pyaedt.csv"
            if not view.export_data_to_csv(str(raw), delimiter=";"):
                raise ValueError("PyAEDT failed to export solution data")
            rows = _read_table(raw, normalized=path, traces=list(data.expressions))
        _publish(path, destination)
    return {**request, "files": [str(destination)], "rows": rows, "new_solve": False}
