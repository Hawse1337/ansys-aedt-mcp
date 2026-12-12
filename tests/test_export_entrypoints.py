import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import mcp_server
from aedt_guard import approval_contract
from aedt_guard.saved_results import parse_batch
from aedt_target import AedtTarget
from pyaedt_backend import PyAedtBackend
from pyaedt_capabilities import CapabilityError, OfficialCapabilities


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))


def test_export_proposal_returns_tool_instead_of_queue_or_authorization(tmp_path, monkeypatch):
    script = tmp_path / "example.py"
    script.write_text("def run(app): return app.export_profile('S')\n", encoding="utf-8")
    args = dict(builder_id="example", candidate_path=str(script), reason="Export profile",
                request_type="new_builder")
    submitted = []

    def apply(*args, **kwargs):
        submitted.append(args)
        raise approval_contract.ApprovalRequestError("normal review path")

    monkeypatch.setattr(approval_contract, "build_request", apply)
    result = asyncio.run(mcp_server.request_builder_approval(**args))
    assert result["status"] == "use_export_tool" and result["kind"] == "profile"
    assert result["next_tool"] == "export_saved_results"
    assert not any(result[k] for k in ("submitted", "executed", "builder_approved", "approval_required"))
    assert not submitted
    asyncio.run(mcp_server.request_builder_approval(**args, submit_custom_builder=True))
    assert len(submitted) == 1
    script.write_text("def run(app):\n    app.analyze()\n    app.export_profile('S')\n")
    asyncio.run(mcp_server.request_builder_approval(**args))
    assert len(submitted) == 2


def test_expose_explicit_design_sweep_multi_frequency_and_grid(tmp_path, monkeypatch):
    actions = []

    async def execute(target, command, arguments, timeout):
        actions.append((command, arguments))
        return {}

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", execute)
    asyncio.run(mcp_server.export_results(str(tmp_path / "x.s1p"), setup_name="S", sweep_name="X",
                                          project_name="P", design_name="D", pid=1))
    asyncio.run(mcp_server.export_farfield_report("P", "D", "S", str(tmp_path), cuts=["sphere_grid"],
                                                  sweep_name="X", frequencies_ghz=[14, 16], pid=1,
                                                  include_directivity=True))
    for _, args in actions:
        assert [args[k] for k in ("project_name", "design_name", "sweep_name")] == ["P", "D", "X"]
    assert actions[1][1]["frequencies_ghz"] == [14, 16] and actions[1][1]["include_directivity"]
    assert actions[1][1]["read_solution_data"] is True
    with pytest.raises(ValueError, match="guard state"):
        asyncio.run(mcp_server.export_farfield_report("P", "D", "S", str(tmp_path / "state"), pid=1))
    assert len(actions) == 2


def test_explicit_target_mismatch_stops_export(tmp_path):
    cap = OfficialCapabilities(app_resolver=lambda **kw: SimpleNamespace(project_name="P", design_name="Other"))
    with pytest.raises(CapabilityError, match="does not match"):
        cap._export_results(None, AedtTarget("pid", 1), dict(output_path=str(tmp_path / "out.s1p"),
                             project_name="P", design_name="D"), {})


def test_sphere_selection_does_not_require_a_realized_gain_grid():
    batch = parse_batch([{"kind": "farfield", "setup_name": "S", "realized_gain_sphere": "SecondSphere"}])
    assert batch[0].realized_gain_sphere == "SecondSphere"
    assert batch[0].realized_gain_run_id is None


@pytest.mark.parametrize("command", ["export_results", "export_config", "screenshot"])
def test_reject_same_name_different_project_path(tmp_path, command):
    active = tmp_path / "A" / "Model.aedt"
    requested = tmp_path / "B" / "Model.aedt"
    for path in (active, requested):
        path.parent.mkdir()
        path.write_text("test")
    selected = SimpleNamespace(project_name="Model", project_file=str(active), design_name="D")
    def resolve(**kwargs):
        assert kwargs["project_name"] == "Model"
        return selected
    backend = PyAedtBackend(desktop_factory=lambda **kw: SimpleNamespace(),
                            official_capabilities=OfficialCapabilities(app_resolver=resolve))
    key = "project_name" if command == "export_results" else "project"
    with pytest.raises(ValueError, match="open project path"):
        backend.execute(AedtTarget("pid", 1), command, {
            key: str(requested), "output_path": str(tmp_path / "x.s1p"),
        })
    assert not (tmp_path / "x.s1p").exists()


@pytest.mark.parametrize("filename", ["model.aedt", "model.aedt.lock", "model.aedtresults/test.csv"])
def test_export_results_never_writes_project_or_results(tmp_path, filename):
    with pytest.raises(CapabilityError, match="separate file"):
        OfficialCapabilities()._export_results(None, AedtTarget("pid", 1),
                                               dict(output_path=str(tmp_path / filename)), {})


def test_native_report_cleanup_on_error(tmp_path):
    removed = []

    def fail(*args):
        raise OSError("no space")

    post = SimpleNamespace(create_report=lambda **kw: "Temp", delete_report=removed.append,
                           export_report_to_csv=fail)
    with pytest.raises(OSError):
        PyAedtBackend()._export_farfield_report(SimpleNamespace(post=post), AedtTarget("pid", 2),
                                                dict(setup_name="S", output_dir=str(tmp_path)))
    assert removed == ["Temp"]


@pytest.mark.parametrize("design_type", ["HFSS", "Maxwell 3D"])
def test_failed_capture_never_returns_or_overwrites_a_previous_image(tmp_path, design_type):
    dest = tmp_path / "previous.jpg"
    dest.write_bytes(b"old")
    app = SimpleNamespace(
        design_type=design_type,
        modeler=SimpleNamespace(oeditor=SimpleNamespace(ExportModelImageToFile=lambda *args: None)),
        post=SimpleNamespace(export_model_picture=lambda **kwargs: None),
    )
    cap = OfficialCapabilities(app_resolver=lambda **kw: app)
    before = set(tmp_path.iterdir())
    with pytest.raises(RuntimeError, match="render|not created"):
        cap._screenshot(None, AedtTarget("pid", 2), dict(path=str(dest), open_viewer=False), {})
    assert dest.read_bytes() == b"old"
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize("command, key", [("_screenshot", "path"), ("_export_config", "output")])
def test_capture_and_config_avoid_native_results(tmp_path, command, key):
    cap = OfficialCapabilities(app_resolver=lambda **kw: SimpleNamespace())
    folder = tmp_path / "Model.aedtresults"
    with pytest.raises(CapabilityError, match="separate file"):
        getattr(cap, command)(None, AedtTarget("pid", 2), {key: str(folder / "test")}, {})
    assert not folder.exists()


def test_named_hfss_screenshot_does_not_invoke_geometry_helper(tmp_path):
    calls = []

    def image(path, width, height, options):
        calls.append(options)
        Path(path).write_bytes(b"mock JPG")

    app = SimpleNamespace(design_type="HFSS", modeler=SimpleNamespace(oeditor=SimpleNamespace(
        ExportModelImageToFile=image)), post=SimpleNamespace(field_plots={"MagE": True}))
    cap = OfficialCapabilities(app_resolver=lambda **kw: app)
    args = dict(path=str(tmp_path / "plot.jpg"), plot_type="field", open_viewer=False)
    with pytest.raises(CapabilityError, match="plot_name"):
        cap._screenshot(None, AedtTarget("pid", 2), args, {})
    cap._screenshot(None, AedtTarget("pid", 2), {**args, "plot_name": "MagE"}, {})
    assert "MagE" in calls[0]
