# -*- coding: utf-8 -*-
"""Tests for the allowlisted builder capability (no AEDT required)."""

from __future__ import annotations

import json
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard.builders import (
    BuilderError,
    get_builder,
    load_allowlist,
    sha256_file,
    validate_output_dir,
    validate_params,
)
from aedt_target import AedtTarget
from pyaedt_capabilities import CapabilityError, OfficialCapabilities


def _entry(tmp_path: Path, body: str = "def run(port=None, project=None, outdir=None, theta_deg=0, family=None):\n"
                                     "    return {'port': port, 'project': project, 'outdir': outdir, 'theta': theta_deg, 'family': family}\n"):
    script = tmp_path / "builder.py"
    script.write_text(body, encoding="utf-8")
    return {
        "script": str(script),
        "sha256": sha256_file(script),
        "entrypoint": "run",
        "params": {
            "theta_deg": {"type": "number", "min": 0, "max": 60, "required": True},
            "family": {"type": "enum", "values": ["A", "B"], "required": True},
        },
        "output_roots": [str(tmp_path / "artifacts")],
    }


def _allowlist(entry):
    return {"version": 1, "builders": {"demo": entry}}


def test_allowlist_accepts_matching_hash_and_typed_params(tmp_path: Path):
    entry = _entry(tmp_path)
    allowlist = _allowlist(entry)
    builder = get_builder(allowlist, "demo")
    cleaned = validate_params(builder, {"theta_deg": 20, "family": "A"})
    assert cleaned == {"theta_deg": 20.0, "family": "A"}


def test_allowlist_rejects_changed_script(tmp_path: Path):
    entry = _entry(tmp_path)
    entry["sha256"] = "0" * 64
    with pytest.raises(BuilderError, match="hash changed"):
        get_builder(_allowlist(entry), "demo")


def test_params_reject_unknown_out_of_range_and_missing(tmp_path: Path):
    builder = get_builder(_allowlist(_entry(tmp_path)), "demo")
    with pytest.raises(BuilderError, match="not allowed"):
        validate_params(builder, {"theta_deg": 20, "family": "A", "evil": 1})
    with pytest.raises(BuilderError, match="above maximum"):
        validate_params(builder, {"theta_deg": 99, "family": "A"})
    with pytest.raises(BuilderError, match="missing required"):
        validate_params(builder, {"theta_deg": 20})
    with pytest.raises(BuilderError, match="one of"):
        validate_params(builder, {"theta_deg": 20, "family": "C"})


def test_output_dir_must_be_inside_allowed_roots(tmp_path: Path):
    entry = _entry(tmp_path)
    entry["output_roots"] = [str(tmp_path / "allowed")]
    allowed = validate_output_dir(entry, str(tmp_path / "allowed" / "run1"))
    assert allowed.endswith("run1")
    with pytest.raises(BuilderError, match="outside"):
        validate_output_dir(entry, str(tmp_path / "elsewhere"))


def test_backend_runs_approved_builder_without_arbitrary_code_gate(tmp_path: Path, monkeypatch):
    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    desktop = SimpleNamespace(
        port=5555,
        odesktop=SimpleNamespace(GetProjectList=lambda: []),
        project_file=None,
        active_project_name=None,
    )
    result = OfficialCapabilities()._run_approved_builder(
        desktop,
        AedtTarget(kind="port", value=5555),
        {
            "builder_id": "demo",
            "params": {"theta_deg": 20, "family": "A"},
            "project_path": str(project),
            "outdir": str(outdir),
            # Caller-supplied execution fields must be ignored; the worker loads the allowlist.
            "script_path": str(tmp_path / "evil.py"),
            "script_sha256": "0" * 64,
            "entrypoint": "evil",
        },
        {},
    )
    assert result["executed"] is True
    assert result["result"]["port"] == 5555
    assert result["result"]["theta"] == 20.0
    assert str(project) in result["result"]["project"]
    assert "evidence_kind" not in result


def test_backend_keeps_numerical_plan_separate_from_builder_artifacts(tmp_path, monkeypatch):
    entry = _entry(
        tmp_path,
        "def run(port=None, project=None, outdir=None, theta_deg=0, family=None):\n"
        "    return {'metrics': {'angle': theta_deg}, 'saved': None}\n",
    )
    entry["auto_registration_policy"] = "numerical-plan-v1"
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    result = OfficialCapabilities()._run_approved_builder(
        SimpleNamespace(port=5555, odesktop=SimpleNamespace(GetProjectList=lambda: [])),
        AedtTarget(kind="port", value=5555),
        {
            "builder_id": "demo",
            "params": {"theta_deg": 20, "family": "A"},
            "project_path": str(project),
            "outdir": str(outdir),
        },
        {},
    )
    assert result["executed"] is True
    assert result["evidence_kind"] == "computed_plan"
    assert result["result"] == {"numerical_plan": {"metrics": {"angle": 20.0}, "saved": None}}
    assert "metrics" not in result and "saved" not in result


@pytest.fixture
def checked_builder(tmp_path, monkeypatch):
    marker = tmp_path / "module_loaded"
    entry = _entry(tmp_path, (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).touch()\n"
        "def run(**kwargs):\n"
        "    return {'ok': True}\n"
    ))
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "work" / "copy.aedt"
    project.parent.mkdir()
    project.touch()
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    paths = {"copy": str(project.parent), "result": str(outdir / "sub")}

    def handle(name):
        return SimpleNamespace(GetName=lambda: name, GetPath=lambda: paths[name])

    native = SimpleNamespace(
        GetProjectList=lambda: list(paths),
        GetProjects=lambda: [handle(name) for name in paths],
        GetActiveProject=lambda: handle("copy"),
    )
    desktop = SimpleNamespace(port=5555, odesktop=native,
                              project_path=lambda name: pytest.fail("would change the active project"))

    def run():
        return OfficialCapabilities()._run_approved_builder(
            desktop, AedtTarget(kind="port", value=5555),
            {"builder_id": "demo", "params": {"theta_deg": 20, "family": "A"},
             "project_path": str(project), "outdir": str(outdir)}, {},
        )

    return SimpleNamespace(run=run, paths=paths, marker=marker, native=native, desktop=desktop)


def test_builder_rejects_unrelated_inactive_project_before_module_load(checked_builder, tmp_path):
    b = checked_builder
    b.paths["original"] = str(tmp_path / "artifacts-old")
    with pytest.raises(CapabilityError, match="preflight.*outside the approved roots.*omit pid/port"):
        b.run()
    assert not b.marker.exists()


def test_mcp_builder_preflight_reports_refused_without_running_or_closing(checked_builder, tmp_path, monkeypatch):
    import asyncio

    import mcp_server
    from pyaedt_backend import PyAedtBackend
    from pyaedt_worker import run_request_line
    from worker_client import WorkerRemoteError
    from worker_protocol import WorkerRequest

    b = checked_builder
    b.paths["copy"] = str(tmp_path / "artifacts")
    b.paths["original"] = str(tmp_path / "work")
    broker = PyAedtBackend(desktop_factory=lambda **kwargs: b.desktop)
    provenance = tmp_path / "runs.jsonl"
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(provenance))

    async def execute(target, command, arguments, timeout):
        assert command == "run_approved_builder"
        request = WorkerRequest.create(command, target, arguments, timeout)
        response, _ = run_request_line(request.to_json(), backend_factory=lambda: broker)
        if not response.ok:
            raise WorkerRemoteError(**response.error)
        return response.result

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", execute)
    monkeypatch.setattr(mcp_server, "disconnect_from_aedt", lambda **kw: pytest.fail("closed user's desktop"))
    result = asyncio.run(mcp_server.run_approved_builder(
        builder_id="demo", project_path=str(tmp_path / "work" / "copy.aedt"),
        outdir=str(tmp_path / "artifacts"), params={"theta_deg": 20, "family": "A"}, port=5555,
    ))
    assert result["refused"] and not result["executed"]
    assert result["reason_code"] == "BUILDER_PROJECT_PREFLIGHT"
    assert "original" in result["reason"] and "omit pid/port" in result["reason"]
    assert json.loads(provenance.read_text(encoding="utf-8").splitlines()[-1])["status"] == "refused"
    assert not b.marker.exists()


@pytest.mark.parametrize("problem", ["unsaved", "missing", "unknown"])
def test_builder_refuses_unverifiable_inventory_before_module_load(checked_builder, problem):
    b = checked_builder
    if problem == "unsaved":
        b.paths["result"] = ""
    elif problem == "missing":
        b.native.GetProjects = lambda: [b.native.GetActiveProject()]
    else:
        b.native.GetProjectList = lambda: None
    with pytest.raises(CapabilityError, match="preflight"):
        b.run()
    assert not b.marker.exists()


def test_builder_checks_all_projects_without_switching(checked_builder):
    b = checked_builder
    assert b.run()["result"] == {"ok": True}
    assert b.marker.exists()


def test_builder_still_checks_newly_opened_projects_after_execution(checked_builder, tmp_path):
    b = checked_builder

    def names():
        if b.marker.exists():
            b.paths["outside"] = str(tmp_path / "other")
        return list(b.paths)

    b.native.GetProjectList = names
    with pytest.raises(CapabilityError, match="postflight.*outside the approved roots"):
        b.run()
    assert b.marker.exists()


def test_mcp_tool_refuses_when_hash_changed(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    Path(entry["script"]).write_text("def run(**kwargs):\n    return {}\n", encoding="utf-8")
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"},
        )
    )
    assert result["refused"] is True
    assert "hash changed" in result["reason"]
    assert result["status"] == "approval_required"
    assert result["next_tool"] == "request_builder_approval"
    assert result["request_template"]["builder_id"] == "demo"

def test_mcp_tool_success_path_uses_unique_copy_and_cleans_work(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    provenance = tmp_path / "optimization_runs.jsonl"
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(provenance))
    project = tmp_path / "source.aedt"
    project.write_text("original-bytes", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    captured = {}

    async def fake_worker_call(command, **kwargs):
        captured.update({"command": command, **kwargs})
        return {"executed": True, "run_id": "worker-123", "script_sha256": entry["sha256"],
                "result": {"saved": str(outdir / "P0_demo.aedt")}}

    monkeypatch.setattr(mcp_server, "_worker_call", fake_worker_call)
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"},
            pid=1234,
        )
    )
    assert result["executed"] is True
    assert captured["command"] == "run_approved_builder"
    args = captured["arguments"]
    assert args["builder_id"] == "demo"
    assert args["params"] == {"theta_deg": 20.0, "family": "A"}
    assert "p0work_" in Path(args["project_path"]).name
    assert project.read_text(encoding="utf-8") == "original-bytes"
    assert not any((outdir / "_work").rglob("*.aedt")) if (outdir / "_work").exists() else True
    assert result["working_project"] == args["project_path"]
    assert result["requested_project"] == str(project.resolve())
    assert result["run_id"].startswith("builder-")
    assert result["worker_run_id"] == "worker-123"
    assert result["script_sha256"] == entry["sha256"]
    assert result["project_sha256"] == sha256_file(project)
    assert result["provenance"]["run_id"] == result["run_id"]
    assert json.loads(provenance.read_text(encoding="utf-8").splitlines()[-1])["run_id"] == result["run_id"]

    async def changed_worker_call(command, **kwargs):
        return {"executed": True, "script_sha256": "0" * 64, "result": {}}

    monkeypatch.setattr(mcp_server, "_worker_call", changed_worker_call)
    with pytest.raises(BuilderError, match="changed during execution"):
        asyncio.run(mcp_server.run_approved_builder(
            builder_id="demo", project_path=str(project), outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"}, pid=1234,
        ))
    failed = json.loads(provenance.read_text(encoding="utf-8").splitlines()[-1])
    assert failed["status"] == "failed"
    assert failed["run_id"].startswith("builder-")
    assert failed["run_id"] != result["run_id"]


def test_mcp_tool_keep_work_preserves_solved_workcopy(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    monkeypatch.setenv("AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT", "0")
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()

    async def fake_worker_call(command, **kwargs):
        return {"executed": True, "script_sha256": entry["sha256"], "result": {}}

    monkeypatch.setattr(mcp_server, "_worker_call", fake_worker_call)
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"},
            pid=1234,
            keep_work=True,
        )
    )
    assert result["work_retained"] is True
    retained = Path(result["work_dir"])
    assert retained.is_dir()
    assert Path(result["working_project"]).is_file()


def test_mcp_tool_requires_physics_contract_when_gate_enabled(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    monkeypatch.setenv("AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT", "1")
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    called = {"worker": False}

    async def fake_worker_call(command, **kwargs):
        called["worker"] = True
        return {"executed": True, "result": {}}

    monkeypatch.setattr(mcp_server, "_worker_call", fake_worker_call)
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"},
            pid=1234,
        )
    )
    assert result["refused"] is True
    assert result["status"] == "physics_contract_required"
    assert result["reason_code"] == "PHYSICS_CONTRACT_REQUIRED"
    assert called["worker"] is False


def test_mcp_tool_timeout_keeps_session_alive(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    state = {"disconnected": False}

    async def fake_launch_aedt(**kwargs):
        return {"pid": 4321, "port": 50051, "managed": True}

    async def fake_worker_call(command, **kwargs):
        raise TimeoutError("simulated long solver")

    async def fake_disconnect(**kwargs):
        state["disconnected"] = True
        return {"disconnected": True}

    monkeypatch.setattr(mcp_server, "launch_aedt", fake_launch_aedt)
    monkeypatch.setattr(mcp_server, "_worker_call", fake_worker_call)
    monkeypatch.setattr(mcp_server, "disconnect_from_aedt", fake_disconnect)
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "A"},
            timeout=1.0,
        )
    )
    assert result["status"] == "timeout"
    assert result["run_id"].startswith("builder-")
    assert result["provenance"]["run_id"] == result["run_id"]
    assert result["timed_out"] is True
    assert result["session_retained"] is True
    assert result["pid"] == 4321
    assert state["disconnected"] is False
    assert result["working_project"]


def test_mcp_tool_refusal_is_audited(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server
    from aedt_guard.managed import state_dir

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    project = tmp_path / "source.aedt"
    project.write_text("{}", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    outdir.mkdir()
    result = asyncio.run(
        mcp_server.run_approved_builder(
            builder_id="demo",
            project_path=str(project),
            outdir=str(outdir),
            params={"theta_deg": 20, "family": "Z"},
            pid=1234,
        )
    )
    assert result["refused"] is True
    audit = state_dir() / "guard_audit.jsonl"
    lines = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        line.get("command") == "run_approved_builder"
        and line.get("outcome") == "refused"
        and "allowlist/params/path refused" in line.get("detail", "")
        for line in lines
    )

def test_reserved_parameter_names_are_rejected(tmp_path: Path):
    builder = get_builder(_allowlist(_entry(tmp_path)), "demo")
    for name in ("port", "project", "outdir"):
        with pytest.raises(BuilderError, match="reserved"):
            validate_params(builder, {"theta_deg": 20, "family": "A", name: 1})


def test_source_version_follows_declared_project_and_design(tmp_path: Path):
    from aedt_guard.builders import sha256_file, target_digest

    project = tmp_path / "design.aedt"
    project.write_bytes(b"version 1")
    digest = sha256_file(project)
    target = {"project_path": str(project), "design": "Lens", "project_sha256": digest}
    assert target_digest({"targets": [target]}, str(project), "Lens") == digest
    assert target_digest({}, str(project), "Lens") is None
    project.write_bytes(b"version 2")
    with pytest.raises(BuilderError, match="declared digest"):
        target_digest({"targets": [target]}, str(project), "Lens")


def test_guard_status_reports_builder_allowlist(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server

    entry = _entry(tmp_path)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text(json.dumps(_allowlist(entry)), encoding="utf-8")
    monkeypatch.setenv("AEDT_GUARD_BUILDERS", str(allowlist))
    monkeypatch.setattr(
        mcp_server.managed_sessions,
        "scan_aedt_processes",
        lambda prune_dead=True: {"managed": [], "unmanaged": [], "enforcement": "managed_only"},
    )
    monkeypatch.setattr(mcp_server.managed_sessions, "list_managed", lambda prune_dead=True: [])
    status = asyncio.run(mcp_server.guard_status())
    assert status["builders"]["exists"] is True
    assert "demo" in status["builders"]["ids"]
    assert "same-user" in status["builders"]["warning"]
    assert status["builders"]["scripts"][0]["builder_id"] == "demo"
