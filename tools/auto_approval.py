# -*- coding: utf-8 -*-
"""Conservative low-risk auto-approval policy for the approver GUI.

Manual approval stays the default. When the operator enables the GUI switch,
only candidates that pass every check below are applied automatically:

* candidate hash still matches the request;
* the file compiles;
* imports are unchanged;
* the top-level function/class set is unchanged;
* no dangerous call/attribute (network, subprocess, eval/exec, file mutation);
* diff is small;
* the inferred parameter schema is valid.

Everything else stays pending for human review. Auto-approval is still a
same-user integrity control, not an OS sandbox: the operator opts in explicitly.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import tempfile
import sys
from pathlib import Path
from typing import Any

from approval_apply import ApprovalApplyError, apply_request, load_allowlist, merge_schema
from approval_inbox import list_pending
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


def low_risk(request: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (safe, reasons). An empty reason list means safe."""
    reasons: list[str] = []
    candidate = Path(str(request.get("candidate") or ""))
    if not candidate.is_file():
        return False, ["candidate file missing"]
    expected = str(request.get("candidate_sha256") or "").lower()
    content = candidate.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected:
        return False, ["candidate changed after request"]
    source = content.decode("utf-8-sig", errors="replace")
    current_path = Path(str(entry.get("script") or ""))
    if not current_path.is_file():
        return False, ["approved script missing"]
    current_content = current_path.read_bytes()
    if hashlib.sha256(current_content).hexdigest() != str(entry.get("sha256") or "").lower():
        return False, ["approved script differs from the allowlist"]
    current = current_content.decode("utf-8-sig", errors="replace")
    try:
        compile(source, str(candidate), "exec")
    except SyntaxError as exc:
        return False, ["candidate does not compile: %s" % exc]
    try:
        tree = ast.parse(source)
        old_tree = ast.parse(current)
    except SyntaxError as exc:
        return False, ["AST parse failed: %s" % exc]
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
    merged, _changes, errors = merge_schema(entry, candidate, request)
    if errors:
        reasons.append("schema invalid: %s" % "; ".join(errors))
    return (not reasons), reasons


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
        PlanChecker(params).check(content)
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
            if request.get("request_type") == "new_builder":
                scope = registration_scope(builders, request)
                params = _review_plan(request, None)
            else:
                if not isinstance(entry, dict):
                    raise ManualReview("unknown builder")
                if (request.get("request_type") or "builder_change") not in ("builder_change", "schema_only"):
                    raise ManualReview("请求类型未知，请人工审查")
                safe, reasons = low_risk(request, entry)
                if not safe:
                    skipped.append({**identity, "reasons": reasons})
                    continue
                if entry.get("auto_registration_policy"):
                    params = _review_plan(request, entry)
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
            )
        except (ApprovalApplyError, ManualReview) as exc:
            skipped.append({**identity, "reasons": [str(exc)]})
            continue
        except (ValueError, TypeError, AttributeError, KeyError, OSError, SyntaxError, ArithmeticError, RuntimeError) as exc:
            skipped.append({**identity, "reasons": ["无法核验这项申请：%s" % exc]})
            continue
        approved.append(result)
    return {"approved": approved, "skipped": skipped}
