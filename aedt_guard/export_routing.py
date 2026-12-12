"""Suggest a fixed export tool. A suggestion never approves, imports or runs a Builder."""
from __future__ import annotations

import ast
import os
import stat
from pathlib import Path

from .field_snapshot import ensure_local_path


_METHODS = {
    "export_touchstone": "touchstone", "ExportNetworkData": "touchstone",
    "export_convergence": "convergence", "export_profile": "profile",
    "export_mesh_stats": "mesh", "export_parametric_results": "parametric",
    "export_variables_to_csv": "variables", "export_design_preview_to_jpg": "preview",
    "export_config": "config", "export_model_picture": "model_image",
    "export_field_plot": "field_plot", "export_field_jpg": "field_image",
    "export_report_to_csv": "report_data", "export_report_to_jpg": "report_image",
    "get_solution_data": "solution_data", "GetSolutionDataPerVariation": "solution_data",
    "export_data_to_csv": "solution_data", "export_farfield_report": "farfield",
    "export_field_file": "fields", "export_field_file_on_grid": "fields",
}
_IMPORTS = {"__future__", "ansys.aedt.core", "math", "re", "stat", "json", "csv",
            "shutil", "pathlib", "hashlib", "typing"}
_BUILTINS = set("""
    ValueError RuntimeError OSError FileNotFoundError Path abs all any bool dict enumerate
    float int isinstance len list max min range round set sorted str sum tuple type zip
""".split())
_READ_METHODS = set("""
    GetName GetPath GetAllReportNames get_setups get_setup get_sweep get_all_report_quantities
    as_posix exists glob is_dir is_file is_relative_to is_symlink iterdir lstat read_bytes
    read_text relative_to resolve rglob stat with_suffix readline hexdigest
    count decode encode endswith get isalpha items join keys lower rsplit split splitlines
    startswith strip upper values
""".split())
_UTILITIES = set("""
    hashlib.file_digest hashlib.sha256 json.dumps json.loads csv.writer
    re.fullmatch re.findall re.match re.search re.split shutil.disk_usage shutil.ignore_patterns
    math.cos math.sin math.radians math.degrees math.floor math.ceil math.sqrt math.isfinite
    math.log10 math.atan2 math.hypot math.isclose
""".split())
_REJECT = (ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda, ast.Delete, ast.Global,
           ast.Nonlocal, ast.AugAssign, ast.NamedExpr)


def _literal(node):
    return node.value if isinstance(node, ast.Constant) else None


def _arg(call, key, index, default=None):
    if len(call.args) > index:
        return _literal(call.args[index])
    return next((_literal(kw.value) for kw in call.keywords if kw.arg == key), default)


def _kind(call, modules):
    method = call.func.attr
    if method == "ExportToFile":
        # This native method has different meanings on different AEDT modules.
        if modules == {"FieldsReporter"} and len(call.args) >= 4:
            return "fields"
        if modules == {"ReportSetup"}:
            return "report_data"
        return None
    if method == "export_3d_model":
        fmt = str(_arg(call, "file_format", 2, ".step")).lower().lstrip(".")
        return {"stp": "step", "step": "step", "sat": "sat"}.get(fmt)
    if method == "export_report_to_file":
        fmt = str(_arg(call, "extension", 2)).lower().lstrip(".")
        return "report_data" if fmt == "csv" else None
    if method in {"export_field_file", "export_field_file_on_grid"}:
        quantity = _arg(call, "quantity", 0)
        if quantity and quantity not in {"E", "H"}:
            return None
    return _METHODS.get(method)


def _snapshot_path(node, assigned):
    """Recognize the archived field readers' copy into out / 'snapshot' / ... ."""
    if isinstance(node, ast.Name):
        node = assigned.get(node.id)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr != "with_suffix" or _arg(node, "suffix", 0) != ".aedtresults":
            return False
        node = assigned.get(getattr(node.func.value, "id", None))
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
        return False
    base = assigned.get(getattr(node.left, "id", None))
    return isinstance(base, ast.BinOp) and isinstance(base.op, ast.Div) and _literal(base.right) == "snapshot"


def _support(call, helpers, assigned, calculators):
    """Narrow vocabulary for point generation, source checks and new export sidecars."""
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in {"Desktop", "Hfss"}:
            flags = {kw.arg: _literal(kw.value) for kw in call.keywords}
            return flags.get("new_desktop") is False and flags.get("close_on_exit", False) is False
        if func.id == "map":
            return bool(call.args) and getattr(call.args[0], "id", None) in {"abs", "float", "int", "str"}
        if func.id == "getattr":
            return _arg(call, "name", 1) == "st_file_attributes"
        return func.id in _BUILTINS or func.id in helpers or call in calculators
    if not isinstance(func, ast.Attribute):
        return False
    method = func.attr
    owner = getattr(func.value, "id", None)
    name = f"{owner}.{method}"
    if method in _READ_METHODS or name in _UTILITIES:
        return True
    if method == "GetModule":
        return _arg(call, "name", 0) in {"FieldsReporter", "ReportSetup", "Solutions"}
    if method in {"CalcStack", "CalcOp", "EnterQty"}:
        return True
    if method == "replace":
        return (_arg(call, "old", 0), _arg(call, "new", 1)) in {("D", "E"), ("d", "e")}
    if method in {"append", "extend"}:
        return isinstance(assigned.get(owner), (ast.List, ast.ListComp))
    if method == "update":
        value = assigned.get(owner)
        return isinstance(value, ast.Dict) or (
            isinstance(value, ast.Call) and getattr(value.func, "id", None) in helpers)
    if method == "open":
        mode = _arg(call, "mode", 0, "r")
        if mode in {"r", "rb", "rt"}:
            return True
        path = assigned.get(owner, func.value)
        return (mode == "x" and isinstance(path, ast.BinOp) and isinstance(path.op, ast.Div)
                and str(_literal(path.right)).endswith((".pts", ".json", ".csv")))
    if method == "mkdir":
        path = assigned.get(owner)
        return (isinstance(path, ast.BinOp) and isinstance(path.op, ast.Div)
                and _literal(path.right) in {"snapshot", "native"}) or (
                    isinstance(func.value, ast.Attribute) and func.value.attr == "parent"
                    and _snapshot_path(func.value.value, assigned))
    if name in {"shutil.copy2", "shutil.copytree"}:
        return len(call.args) >= 2 and _snapshot_path(call.args[1], assigned)
    return False


def _scope(root, helpers, modules):
    # Keep local collections separate from app objects in other functions.
    nodes = [root]
    for node in nodes:
        nodes.extend(child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.FunctionDef))
    assigned = {n.targets[0].id: n.value for n in nodes if isinstance(n, ast.Assign)
                and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
    calculators = set()
    writers = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            if any(alias.name not in _IMPORTS or alias.asname for alias in node.names):
                return None
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in _IMPORTS or any(a.asname or a.name == "*" for a in node.names):
                return None
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            return None
        if isinstance(node, ast.Attribute) and (
            isinstance(node.ctx, ast.Store) or node.attr.startswith("__") and node.attr != "__version__"
        ):
            return None
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            if not isinstance(assigned.get(getattr(node.value, "id", None)), (ast.Dict, ast.DictComp)):
                return None
        if isinstance(node, ast.withitem) and isinstance(node.context_expr, ast.Call):
            opener = node.context_expr
            if getattr(opener.func, "attr", None) == "open" and _arg(opener, "mode", 0) == "x":
                if isinstance(node.optional_vars, ast.Name):
                    writers.add(node.optional_vars.id)
        # A field reader can loop over (reporter.EnterQty, q), (reporter.CalcOp, op).
        if isinstance(node, ast.For) and isinstance(node.target, ast.Tuple) and isinstance(node.iter, ast.Tuple):
            if node.target.elts and node.iter.elts and all(
                isinstance(pair, ast.Tuple) and len(pair.elts) == 2
                and getattr(pair.elts[0], "attr", None) in {"EnterQty", "CalcOp"}
                for pair in node.iter.elts
            ):
                method = getattr(node.target.elts[0], "id", None)
                calculators.update(c for c in ast.walk(node) if isinstance(c, ast.Call)
                                   and isinstance(c.func, ast.Name) and c.func.id == method)

    exports = set()
    referenced = set()
    for call in (n for n in nodes if isinstance(n, ast.Call)):
        if isinstance(call.func, ast.Name) and call.func.id in helpers:
            referenced.add(call.func.id)
        if isinstance(call.func, ast.Attribute):
            kind = _kind(call, modules)
            if kind:
                exports.add(kind)
                continue
            owner = getattr(call.func.value, "id", None)
            if call.func.attr == "write" and owner in writers:
                continue
            if (call.func.attr == "dump" and owner == "json" and len(call.args) > 1
                    and getattr(call.args[1], "id", None) in writers):
                continue
            if call.func.attr == "writerow" and isinstance(assigned.get(owner), ast.Call):
                writer = assigned[owner]
                if (getattr(writer.func, "attr", None) == "writer" and writer.args
                        and getattr(writer.args[0], "id", None) in writers):
                    continue
        if not _support(call, helpers, assigned, calculators):
            return None
    return exports, referenced


def _classify(tree):
    nodes = list(ast.walk(tree))
    if len(nodes) > 24_000 or any(isinstance(n, _REJECT) for n in nodes):
        return None
    defs = [n for n in nodes if isinstance(n, ast.FunctionDef)]
    helpers = {n.name: n for n in defs}
    if len(helpers) != len(defs) or helpers.get("run") not in tree.body:
        return None
    modules = {_arg(c, "name", 0) for c in nodes if isinstance(c, ast.Call)
               and getattr(c.func, "attr", None) == "GetModule"}
    if _scope(tree, helpers, modules) != (set(), set()):
        return None
    graph = {name: _scope(node, helpers, modules) for name, node in helpers.items()}
    if None in graph.values():
        return None
    pending = {"run"}
    seen = set()
    kinds = set()
    while pending:
        current = pending.pop()
        seen.add(current)
        exports, referenced = graph[current]
        kinds.update(exports)
        pending.update(referenced - seen)
    return kinds


def suggest_export_tool(candidate_path: str) -> dict | None:
    """Return a rerouting hint only. Unknown or mixed scripts keep their normal review path."""
    try:
        path = Path(candidate_path)
        if path.suffix.casefold() != ".py":
            return None
        path = ensure_local_path(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 256 * 1024:
            return None
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return None
            source = stream.read(info.st_size + 1)
            if len(source) != info.st_size or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
                return None
        kinds = _classify(ast.parse(source.decode("utf-8-sig"), filename=str(path)))
    except (OSError, ValueError, TypeError, SyntaxError, RecursionError, OverflowError):
        return None
    if not kinds:
        return None
    if kinds == {"fields"}:
        return {"next_tool": "export_saved_fields", "kind": None,
                "guidance": "Pass the archived project, design, solution, GHz frequencies and XYZ "
                            "points or a .pts file. Compute derived values offline."}
    if kinds == {"report_image"}:
        return {"next_tool": "export_report_image", "kind": None,
                "guidance": "Use report_name for a saved report or report_specs for a temporary plot."}
    batch = sorted(kinds - {"fields"})
    hint = ("Supply the saved project, design, fresh output directory and an exports array. "
            f"Include the required options for each kind in {batch}.")
    if "fields" in kinds:
        hint += " Call export_saved_fields separately for complex E/H at XYZ points."
    return {"next_tool": "export_saved_results", "kind": batch[0] if len(kinds) == 1 else None,
            "guidance": hint}
