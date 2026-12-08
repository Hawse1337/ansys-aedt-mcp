"""First registrations are assessed as data-only plans with existing operator scope."""
import ast
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import approval_apply
import approval_inbox
import auto_approval
from aedt_guard import approval_contract as contract


PLAN = (
    "import math\n"
    "def run(width_mm: float = 2.0, **kwargs):\n"
    "    radius = width_mm / 2\n"
    "    return {'radius_mm': radius, 'area_mm2': math.pi * radius ** 2}\n"
)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    old = tmp_path / "previous.py"
    old.write_text("def run(**kwargs): return {}\n", encoding="utf-8")
    root = (tmp_path / "outputs").resolve()
    registry = tmp_path / "builders.json"
    entry = {"script": str(old), "sha256": hashlib.sha256(old.read_bytes()).hexdigest(),
             "entrypoint": "run", "params": {}, "output_roots": [str(root)]}
    registry.write_text(json.dumps({"builders": {"known": entry}}), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(registry))
    monkeypatch.setenv("AEDT_APPROVAL_REQUESTS_DIR", str(tmp_path / "requests"))
    return registry


def submit(tmp_path, name="geometry", code=PLAN, *, output=None, targets=None, params=None):
    script = tmp_path / (name + ".py")
    script.write_text(code, encoding="utf-8")
    if params is None:
        params = [{"name": "width_mm", "type": "number", "min": 0.2, "max": 120}]
    return contract.build_request(name, str(script), "model dimensions", request_type="new_builder",
                                  output_roots=[str(output or tmp_path / "outputs" / name)],
                                  targets=targets, new_params=params)


def scan(registry):
    return auto_approval.auto_approve_pending(allowlist_path=registry, approved_dir=registry.parent / "approved")


def test_model_plan_auto_registers_and_retains_strict_policy_for_later_edits(registry, tmp_path):
    row, _ = submit(tmp_path)
    report = scan(registry)
    assert report["skipped"] == []
    approved, = report["approved"]
    assert approved["request_id"] == row["request_id"] and approved["auto_approved"]
    entry = approval_apply.load_allowlist(registry)["builders"]["geometry"]
    assert entry["auto_registration_policy"] == "numerical-plan-v1"
    assert entry["approval"]["auto_approved"]
    assert entry["params"]["width_mm"]["max"] == 120
    assert entry["sha256"] == hashlib.sha256(Path(entry["script"]).read_bytes()).hexdigest()
    assert approval_inbox.status_label(approval_inbox.list_history()[0]) == "自动通过"
    # Even a small edit with exactly the same imports and function names must still be a plan.
    path = tmp_path / "new_version.py"
    path.write_text(PLAN.replace("radius = width_mm / 2", "radius = str(width_mm).strip()"), encoding="utf-8")
    changed, _ = contract.build_request("geometry", str(path), "different calculation")
    assert not scan(registry)["approved"]
    assert [r["request_id"] for r in approval_inbox.list_pending()] == [changed["request_id"]]
    assert approval_apply.load_allowlist(registry)["builders"]["geometry"] == entry


def test_large_bounded_plan_is_approved_but_unverified_operation_is_reported(registry, tmp_path):
    declarations = "def run(width_mm=2.0, **kwargs):\n" + "".join(
        f"    dimension_{i} = width_mm + {i}\n" for i in range(110)
    )
    code = declarations + "    return {'width': dimension_109}\n"
    assert sum(1 for _ in ast.walk(ast.parse(code))) > 600
    safe, _ = submit(tmp_path, "large_plan", code=code)
    unsafe, _ = submit(
        tmp_path, "large_script",
        code=declarations + "    model = modeler.create_box(dimension_109)\n" + code.splitlines()[-1] + "\n",
    )

    report = scan(registry)

    assert [row["request_id"] for row in report["approved"]] == [safe["request_id"]]
    reason, = report["skipped"]
    assert reason["request_id"] == unsafe["request_id"]
    assert "第 112 行" in reason["reasons"][0]
    assert "modeler.create_box()" in reason["reasons"][0]


@pytest.mark.parametrize(("statement", "finding"), [
    ("    return width_mm" + " + 1" * 70 + "\n", "语法嵌套"),
    ("    repeated_0 = [width_mm, width_mm]\n" + "".join(
        f"    repeated_{i} = [repeated_{i-1}, repeated_{i-1}]\n" for i in range(1, 12)
    ) + "    return repeated_11\n", "展开成本"),
])
def test_plan_still_bounds_depth_and_expanded_output(registry, tmp_path, statement, finding):
    row, _ = submit(tmp_path, code="def run(width_mm=2.0, **kwargs):\n" + statement)

    report = scan(registry)

    assert not report["approved"]
    skipped, = report["skipped"]
    assert skipped["request_id"] == row["request_id"]
    assert finding in skipped["reasons"][0]


def test_aedt_review_explains_project_operations_before_hash_import(registry, tmp_path):
    code = (
        "from hashlib import sha256\n"
        "from ansys.aedt.core import Hfss\n"
        "def run(width_mm=2.0, **kwargs):\n"
        "    hfss = Hfss()\n"
        "    hfss.modeler.create_box([0, 0, 0], [width_mm, 1, 1])\n"
        "    hfss.save_project()\n"
        "    return {'width': width_mm}\n"
    )
    request, _ = submit(tmp_path, code=code)
    report = scan(registry)
    assert not report["approved"]
    skip, = report["skipped"]
    assert skip["request_id"] == request["request_id"]
    reason, = skip["reasons"]
    assert "第 5 行" in reason and "hfss.modeler.create_box" in reason
    assert "第 6 行" in reason and "hfss.save_project" in reason
    assert "hashlib" not in reason


@pytest.mark.parametrize("direct", [False, True])
def test_manual_review_promotes_an_automatically_registered_plan(registry, tmp_path, direct):
    submit(tmp_path)
    assert scan(registry)["approved"]
    previous = approval_apply.load_allowlist(registry)["builders"]["geometry"]
    assert previous["auto_registration_policy"]
    if direct:
        approval_apply.commit_manual_entry(registry, "geometry", previous, previous)
    else:
        path = tmp_path / "reviewed_revision.py"
        path.write_text(PLAN.replace("width_mm / 2", "width_mm / 2.0"), encoding="utf-8")
        request, _ = contract.build_request("geometry", str(path), "reviewed geometry update")
        approval_apply.apply_request(request, allowlist_path=registry, approved_dir=tmp_path / "approved")
    current = approval_apply.load_allowlist(registry)["builders"]["geometry"]
    assert "auto_registration_policy" not in current
    assert current["approval"]["auto_approved"] is False


@pytest.mark.parametrize("code", [
    "from pathlib import PurePath\ndef run(width_mm=2.0, **kwargs): return 1",
    "def run(width_mm=2.0, **kwargs): return kwargs.get('width_mm')",
    "def run(width_mm=2.0, **kwargs):\n    while width_mm: pass\n    return width_mm",
    "def run(width_mm=2.0, **kwargs): return 'a' * width_mm",
    "def run(width_mm=2.0, **kwargs): return width_mm ** width_mm",
    "def run(width_mm=2.0, **kwargs): return sum([width_mm])",
    "def run(width_mm=2.0): return width_mm",
])
def test_unverified_operations_stay_pending(registry, tmp_path, code):
    row, _ = submit(tmp_path, code=code)
    report = scan(registry)
    assert not report["approved"]
    skip, = report["skipped"]
    assert skip["request_id"] == row["request_id"] and skip["reasons"]
    assert skip["candidate_sha256"] == row["candidate_sha256"]
    assert approval_inbox.list_pending()[0]["request_id"] == row["request_id"]
    assert "geometry" not in approval_apply.load_allowlist(registry)["builders"]


def test_held_and_malformed_requests_do_not_block_later_requests(registry, tmp_path):
    first, _ = submit(tmp_path)
    outside, _ = submit(tmp_path, "outside", output=tmp_path / "other")
    bad, path = submit(tmp_path, "bad")
    bad["new_params"] = {"invalid": "shape"}
    path.write_text(json.dumps(bad), encoding="utf-8")
    report = scan(registry)
    assert [r["request_id"] for r in report["approved"]] == [first["request_id"]]
    assert {r["request_id"] for r in report["skipped"]} == {outside["request_id"], bad["request_id"]}
    assert all(r["builder_id"] and r["reasons"] for r in report["skipped"])


def test_missing_declaration_and_modified_file_are_held(registry, tmp_path):
    first, _ = submit(tmp_path, "implicit", params=[])
    second, _ = submit(tmp_path, "changed")
    Path(second["candidate"]).write_text(PLAN + "# changed", encoding="utf-8")
    report = scan(registry)
    assert not report["approved"]
    skips = {r["request_id"]: " ".join(r["reasons"]) for r in report["skipped"]}
    assert "width_mm" in skips[first["request_id"]]
    assert "摘要" in skips[second["request_id"]]


@pytest.mark.parametrize("change", ["request_scope", "request_type", "candidate", "registry_scope", "case_collision"])
def test_apply_rechecks_identity_and_scope_after_assessment(registry, tmp_path, monkeypatch, change):
    row, path = submit(tmp_path)
    apply = auto_approval.apply_request
    def interleaved(request, **kwargs):
        if change == "candidate":
            Path(row["candidate"]).write_text(PLAN + "# later", encoding="utf-8")
        elif change.startswith("request"):
            altered = json.loads(path.read_text(encoding="utf-8"))
            if change == "request_scope":
                altered["new_builder"]["output_roots"] = [str(tmp_path.parent)]
            else:
                altered["request_type"] = "builder_change"
            path.write_text(json.dumps(altered), encoding="utf-8")
        else:
            data = approval_apply.load_allowlist(registry)
            if change == "registry_scope":
                data["builders"]["known"]["output_roots"] = [str(tmp_path / "different")]
            else:
                data["builders"]["GEOMETRY"] = data["builders"]["known"]
            approval_apply.save_allowlist(registry, data)
        return apply(request, **kwargs)
    monkeypatch.setattr(auto_approval, "apply_request", interleaved)
    report = scan(registry)
    assert not report["approved"] and report["skipped"][0]["request_id"] == row["request_id"]
    assert "geometry" not in approval_apply.load_allowlist(registry)["builders"]
    assert path.is_file()


def test_restricted_targets_and_scopes_cannot_be_widened(registry, tmp_path):
    data = approval_apply.load_allowlist(registry)
    target = {"design": "Plan", "project_path": str((tmp_path / "plan.aedt").resolve())}
    data["builders"]["known"]["targets"] = [target]
    approval_apply.save_allowlist(registry, data)
    scoped, _ = submit(tmp_path, "scoped", targets=[target])
    wide, _ = submit(tmp_path, "wide")
    report = scan(registry)
    assert [r["request_id"] for r in report["approved"]] == [scoped["request_id"]]
    assert [r["request_id"] for r in report["skipped"]] == [wide["request_id"]]
    data = approval_apply.load_allowlist(registry)
    del data["builders"]["known"]
    approval_apply.save_allowlist(registry, data)
    submit(tmp_path, "child", output=tmp_path / "outputs" / "scoped" / "child", targets=[target])
    assert not scan(registry)["approved"]
