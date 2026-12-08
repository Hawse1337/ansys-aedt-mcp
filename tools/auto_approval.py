# -*- coding: utf-8 -*-
"""Review numerical plans and changes to already approved Builders."""
from __future__ import annotations

import ast
import difflib
import hashlib
import math
import tempfile
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from approval_apply import ApprovalApplyError, apply_request, load_allowlist, merge_schema
from approval_inbox import list_pending
from builder_schema import validate_schema
from registration_policy import ManualReview, PlanChecker, registration_scope
try:
    from guard_builder_preflight import preflight_candidate
except ModuleNotFoundError:  # Source GUI launched from outside an older editable install.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from guard_builder_preflight import preflight_candidate

_DANGEROUS_NAMES = {
    "eval", "exec", "compile", "__import__", "open",
    "system", "popen", "spawn", "spawnl", "spawnv", "kill", "terminate",
    "remove", "unlink", "rmdir", "removedirs", "rename", "replace",
    "write_text", "write_bytes", "mkdir", "makedirs", "chmod", "chown",
}
_DANGEROUS_ATTR_PREFIXES = (
    "subprocess.",
    "socket.",
    "urllib.",
    "requests.",
    "httpx.",
    "ctypes.",
    "shutil.",
    "os.",
    "sys.modules",
)
_MAX_DIFF_LINES = 300
_SOURCE_INSPECTION = {"__file__", "__code__", "__defaults__", "__kwdefaults__", "getsource", "getsourcelines"}


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _dangerous_usage(tree: ast.AST) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in _DANGEROUS_NAMES:
                findings.append("call %s()" % name)
            if isinstance(node.func, ast.Attribute):
                chain = _attr_chain(node.func)
                if any(chain.startswith(prefix) for prefix in _DANGEROUS_ATTR_PREFIXES):
                    findings.append("attribute %s" % chain)
        elif isinstance(node, ast.Attribute):
            chain = _attr_chain(node)
            if any(chain.startswith(prefix) for prefix in _DANGEROUS_ATTR_PREFIXES):
                findings.append("attribute %s" % chain)
    return sorted(set(findings))


def _attr_chain(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _imports(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = "." * int(node.level or 0) + (node.module or "")
            names.update(module + "." + alias.name for alias in node.names)
    return names


def _top_level_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    return functions, classes


def _diff_line_count(before: str, after: str) -> int:
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="")
    return sum(1 for line in diff if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))


def _float_literal(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and type(node.value) is float:
        return node.value
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub))
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) is float):
        return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    return None


def _uses_source_or_dynamic_code(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node.func) in {"eval", "exec", "compile", "__import__"}:
            return True
        if isinstance(node, (ast.Name, ast.Attribute)) and _call_name(node) in _SOURCE_INSPECTION:
            return True
    return False


def _defaults_in_approved_ranges(before: ast.Module, after: ast.Module, entry: dict[str, Any]) -> bool:
    """An accepted default is a value the broker could already pass as a float."""
    name = entry.get("entrypoint", "run")
    new_tree = deepcopy(after)
    old_run = [stmt for stmt in before.body if isinstance(stmt, ast.FunctionDef) and stmt.name == name]
    new_run = [stmt for stmt in new_tree.body if isinstance(stmt, ast.FunctionDef) and stmt.name == name]
    if (len(old_run) != 1 or len(new_run) != 1 or old_run[0].decorator_list
            or old_run[0].args.posonlyargs or new_run[0].args.posonlyargs):
        return False
    old, new = old_run[0].args, new_run[0].args
    for old_defaults, new_defaults, arguments in ((old.defaults, new.defaults, new.args),
                                                   (old.kw_defaults, new.kw_defaults, new.kwonlyargs)):
        if len(old_defaults) != len(new_defaults) or len(arguments) < len(new_defaults):
            return False
        offset = len(arguments) - len(new_defaults)
        for index, (prior, revised) in enumerate(zip(old_defaults, new_defaults)):
            if revised is None or prior is None:
                if prior is revised:
                    continue
                return False
            if ast.dump(prior) == ast.dump(revised):
                continue
            parameter = arguments[offset + index].arg
            spec = (entry.get("params") or {}).get(parameter, {})
            lo, hi = spec.get("min"), spec.get("max")
            if (parameter in {"port", "project", "outdir"} or spec.get("type") != "number"
                    or spec.get("required") or type(lo) not in (float, int) or type(hi) not in (float, int)
                    or not math.isfinite(lo) or not math.isfinite(hi)):
                return False
            values = (_float_literal(prior), _float_literal(revised))
            if not all(value is not None and math.isfinite(value) and lo <= value <= hi for value in values):
                return False
            new_defaults[index] = prior
    return ast.dump(before) == ast.dump(new_tree)


def _review_update(
    request: dict[str, Any], entry: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str], bool]:
    """Assess the candidate bytes and return the schema to recheck before commit."""
    reasons: list[str] = []
    candidate = Path(str(request.get("candidate") or ""))
    if not candidate.is_file():
        return None, ["candidate file missing"], False
    expected = str(request.get("candidate_sha256") or "").lower()
    content = candidate.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected:
        return None, ["candidate changed after request"], False
    source = content.decode("utf-8-sig", errors="replace")
    current_path = Path(str(entry.get("script") or ""))
    if not current_path.is_file():
        return None, ["approved script missing"], False
    current_content = current_path.read_bytes()
    if hashlib.sha256(current_content).hexdigest() != str(entry.get("sha256") or "").lower():
        return None, ["approved script differs from the allowlist"], False
    if entry.get("auto_registration_policy"):
        # A previously admitted plan still uses the positive grammar, even
        # when a valid numerical revision has a large text diff.
        return _review_plan(request, entry), [], False
    current = current_content.decode("utf-8-sig", errors="replace")
    try:
        compile(content, str(candidate), "exec")
    except SyntaxError as exc:
        return None, ["candidate does not compile: %s" % exc], False
    try:
        tree = ast.parse(content)
        old_tree = ast.parse(current_content)
    except SyntaxError as exc:
        return None, ["AST parse failed: %s" % exc], False

    if (not request.get("new_params") and not request.get("new_enum_values")
            and not _uses_source_or_dynamic_code(old_tree)
            and (ast.dump(tree) == ast.dump(old_tree) or _defaults_in_approved_ranges(old_tree, tree, entry))):
        existing = entry.get("params", {})
        errors = validate_schema(existing)
        if errors:
            return None, ["schema invalid: %s" % "; ".join(errors)], False
        # Source inference suggests all branches it finds, including choices
        # deliberately left out of the manually approved contract.
        return existing, [], True

    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "candidate.py"
        snapshot.write_bytes(content)
        merged, _, errors = merge_schema(entry, snapshot, request)
    if errors:
        return None, ["schema invalid: %s" % "; ".join(errors)], False
    old_imports = _imports(old_tree)
    new_imports = _imports(tree)
    added_imports = sorted(new_imports - old_imports)
    if added_imports:
        reasons.append("new imports: %s" % ", ".join(added_imports))
    old_funcs, old_classes = _top_level_names(old_tree)
    new_funcs, new_classes = _top_level_names(tree)
    if new_funcs != old_funcs:
        reasons.append("top-level function set changed")
    if new_classes != old_classes:
        reasons.append("top-level class set changed")
    dangerous = _dangerous_usage(tree)
    if dangerous:
        reasons.append("dangerous calls/attributes: %s" % ", ".join(dangerous[:8]))
    changed = _diff_line_count(current, source)
    if changed > _MAX_DIFF_LINES:
        reasons.append("diff too large: %d changed lines" % changed)
    return merged, reasons, False


def low_risk(request: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (safe, reasons). An empty reason list means safe."""
    try:
        _, reasons, _ = _review_update(request, entry)
    except ManualReview as exc:
        return False, [str(exc)]
    return not reasons, reasons


def _review_plan(request, entry):
    candidate = Path(request["candidate"])
    if candidate.suffix.lower() != ".py" or not candidate.is_file():
        raise ManualReview("候选文件必须是现有的 Python 脚本")
    with candidate.open("rb") as handle:
        content = handle.read(32_769)
    if len(content) > 32_768:
        raise ManualReview("候选文件超过 32 KiB，请人工审查")
    if hashlib.sha256(content).hexdigest() != str(request["candidate_sha256"]).lower():
        raise ManualReview("候选文件已变化，与申请摘要不符")
    # Preflight and schema inference accept a filename. Give both the exact
    # reviewed bytes, even if another process edits the candidate meanwhile.
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "candidate.py"
        snapshot.write_bytes(content)
        try:
            report = preflight_candidate(snapshot, entry=entry or {}, request=request)
        except ValueError as exc:
            raise ManualReview("候选预检未通过：%s" % exc) from exc
        if not report["ok"] or report["risk_level"] != "low":
            raise ManualReview("预检发现需要人工审查的操作：" + "、".join(report["risk_findings"]))
        params, _, errors = merge_schema(entry or {}, snapshot, request)
        if errors:
            raise ManualReview("参数表无效：" + "；".join(errors))
        declared = set((entry or {}).get("params", {})) | {p["name"] for p in request.get("new_params", [])}
        missing = sorted(set(params) - declared)
        if missing:
            raise ManualReview("以下参数需要显式申报：" + "、".join(missing))
        try:
            PlanChecker(params).check(content)
        except ManualReview as exc:
            raise ManualReview(f"{exc}。自动登记只支持无工程或文件副作用的数值方案。") from exc
    return params


def auto_approve_pending(
    *,
    allowlist_path: str | Path,
    approved_dir: str | Path,
    decided_by: str = "auto-low-risk",
) -> dict[str, Any]:
    """Apply every currently pending low-risk request; return a report."""
    data = load_allowlist(allowlist_path)
    builders = data.get("builders") or {}
    approved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for request in list_pending():
        identity = {key: request.get(key) for key in ("request_id", "builder_id", "candidate_sha256", "_mtime")}
        try:
            builder_id = request["builder_id"]
            if not isinstance(builder_id, str):
                raise ManualReview("Builder 名称无效")
            entry = builders.get(builder_id)
            scope = None
            params = None
            preserve_schema = False
            if request.get("request_type") == "new_builder":
                scope = registration_scope(builders, request)
                params = _review_plan(request, None)
            else:
                if not isinstance(entry, dict):
                    raise ManualReview("unknown builder")
                if (request.get("request_type") or "builder_change") not in ("builder_change", "schema_only"):
                    raise ManualReview("请求类型未知，请人工审查")
                params, reasons, preserve_schema = _review_update(request, entry)
                if reasons:
                    skipped.append({**identity, "reasons": reasons})
                    continue
            result = apply_request(
                request,
                allowlist_path=allowlist_path,
                approved_dir=approved_dir,
                decided_by=decided_by,
                note="auto-approved low risk",
                auto_approved=True,
                expected_entry=entry,
                expected_params=params,
                registration_scope=scope,
                preserve_schema=preserve_schema,
            )
        except (ApprovalApplyError, ManualReview) as exc:
            skipped.append({**identity, "reasons": [str(exc)]})
            continue
        except (ValueError, TypeError, AttributeError, KeyError, OSError, SyntaxError, ArithmeticError, RuntimeError) as exc:
            skipped.append({**identity, "reasons": ["无法核验这项申请：%s" % exc]})
            continue
        approved.append(result)
    return {"approved": approved, "skipped": skipped}
