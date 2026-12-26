"""MCP solve admission with a private ledger and no real AEDT or approval requests."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import mcp_server as server
from aedt_guard import builders, resources
from worker_client import WorkerTimeoutError


@pytest.fixture(autouse=True)
def isolated_scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AEDT_RESOURCE_DIR", str(tmp_path / "resources"))
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(tmp_path / "runs.jsonl"))
    monkeypatch.setattr(resources, "_sample", lambda: dict(
        physical_cores=16, logical_cores=32, cpu_percent=0,
        total_memory_gb=64, available_memory_gb=60,
    ))
    monkeypatch.setattr(resources, "_birth", lambda pid: 1.0)
    monkeypatch.setattr(resources, "_rss", lambda pid: 0)
    monkeypatch.setattr(resources.managed, "managed_record", lambda **kw: None)
    monkeypatch.setattr(server, "launch_aedt", AsyncMock(side_effect=AssertionError("unexpected launch")))
    monkeypatch.setattr(server, "_worker_call", AsyncMock(side_effect=AssertionError("unexpected worker")))
    resources.update_policy({"enabled": True, "cores_per_job": 4, "max_parallel": 2})
    yield
    assert not server._solve_monitors


@pytest.fixture
def builder(tmp_path, monkeypatch):
    project = tmp_path / "original.aedt"
    project.write_bytes(b"original")
    script = tmp_path / "fixture.py"
    script.write_text("# fixture only", encoding="utf-8")
    outdir = tmp_path / "output"
    entry = {
        "script": str(script), "sha256": builders.sha256_file(script), "entrypoint": "run",
        "output_roots": [str(outdir)], "params": {"num_cores": {"type": "number"}},
    }
    monkeypatch.setattr(builders, "load_allowlist", lambda: {"builders": {"demo": entry}})
    monkeypatch.setenv("AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT", "0")
    return dict(builder_id="demo", project_path=str(project), outdir=str(outdir),
                params={"num_cores": 3}), entry


def test_status_tool_is_read_only_and_does_not_attach():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert not tools["get_resource_status"].inputSchema["properties"]
    assert asyncio.run(server.get_resource_status())["available_slots"] == 2
    server._worker_call.assert_not_awaited()


def test_builder_approval_precedes_reservation(builder, monkeypatch):
    request, entry = builder
    entry["sha256"] = "0" * 64
    acquire = AsyncMock()
    monkeypatch.setattr(server, "acquire_async", acquire)
    assert asyncio.run(server.run_approved_builder(**request))["approval_required"]
    acquire.assert_not_awaited()


@pytest.mark.parametrize("pid", [None, 99])
def test_busy_builder_does_not_launch_copy_or_disconnect(builder, monkeypatch, pid):
    request, _ = builder
    disconnect = AsyncMock()
    monkeypatch.setattr(server, "disconnect_from_aedt", disconnect)
    out = Path(request["outdir"])
    owner = resources.Lease("existing", pid=55, key="out:" + str(out.resolve()).casefold()).acquire()
    try:
        reply = asyncio.run(server.run_approved_builder(**request, pid=pid, timeout=0.01))
        assert reply["reason_code"] == "RESOURCE_BUSY" and not reply["executed"]
        assert not out.exists()
        assert Path(request["project_path"]).read_bytes() == b"original"
        status = resources.resource_status()
        assert status["waiting"] == 0 and status["jobs"][0]["id"] == owner.id
        server.launch_aedt.assert_not_awaited()
        server._worker_call.assert_not_awaited()
        disconnect.assert_not_awaited()
    finally:
        owner.release()


def test_builder_admission_precedes_launch_then_binds_and_releases(builder, monkeypatch):
    request, entry = builder

    async def launch(**kwargs):
        status = resources.resource_status()
        assert status["reserved_cores"] == 3 and status["jobs"][0]["pid"] is None
        return {"pid": 44, "port": 50044, "managed": True}

    async def worker(command, **kwargs):
        assert command == "run_approved_builder" and kwargs["pid"] == 44
        assert resources.resource_status()["jobs"][0]["pid"] == 44
        with pytest.raises(resources.ResourceBusy):
            await server.analyze_design(port=50044)
        return {"executed": True, "script_sha256": entry["sha256"]}

    monkeypatch.setattr(server, "launch_aedt", launch)
    monkeypatch.setattr(server, "_worker_call", worker)
    result = asyncio.run(server.run_approved_builder(**request))
    assert result["executed"] and not Path(result["working_project"]).exists()
    assert resources.resource_status()["jobs"] == []


@pytest.mark.parametrize("failure", [asyncio.CancelledError, WorkerTimeoutError, TimeoutError])
def test_builder_uncertain_exit_keeps_lease_and_work(builder, monkeypatch, failure):
    request, _ = builder
    monkeypatch.setattr(server, "_worker_call", AsyncMock(side_effect=failure("uncertain")))
    call = server.run_approved_builder(**request, pid=44)
    if failure is asyncio.CancelledError:
        with pytest.raises(failure):
            asyncio.run(call)
    else:
        assert asyncio.run(call)["work_retained"]
    assert resources.resource_status()["jobs"][0]["state"] == "uncertain"
    assert next(Path(request["outdir"]).rglob("*.aedt")).read_bytes() == b"original"


@pytest.mark.parametrize("enabled", [True, False])
def test_nonblocking_start_waits_through_startup_idle_before_release(monkeypatch, enabled):
    resources.update_policy({"enabled": enabled})
    monkeypatch.setattr(server, "_SOLVE_POLL_S", 0)

    async def exercise():
        events = iter([False, True, False])
        done = asyncio.Event()

        async def worker(command, *, pid, port, arguments, timeout):
            assert pid == 45 and port is None
            if command == "start_analysis":
                assert arguments.get("num_cores") == (4 if enabled else None)
                assert arguments.get("use_auto_settings") is (False if enabled else None)
                return {"started": True}
            assert command == "analysis_status" and arguments == {"desktop_only": True}
            assert resources.resource_status()["running"] == 1
            running = next(events)
            if running:
                done.set()
            return {"running": running}

        monkeypatch.setattr(server, "_worker_call", worker)
        result = await server.start_analysis("P", "D", "S", pid=45)
        assert result == {"started": True} and resources.resource_status()["running"] == 1
        monitor = server._solve_monitors[server._target(45, None)]
        await asyncio.wait_for(monitor, 2)
        assert done.is_set() and not resources.resource_status()["jobs"]

    asyncio.run(exercise())


def test_aggregate_cores_and_refusal_release(monkeypatch):
    async def submit(command, **kwargs):
        assert resources.resource_status()["reserved_cores"] == 6
        assert kwargs["arguments"]["num_cores"] == 3
        assert kwargs["arguments"]["use_auto_settings"] is False
        return {"validation_passed": False, "started": False}

    monkeypatch.setattr(server, "_worker_call", submit)
    asyncio.run(server.analyze_design(port=50046, num_cores=3, num_tasks=2))
    assert resources.resource_status()["jobs"] == []


def test_2023r1_named_hfss_setup_releases_without_unsupported_poll(monkeypatch):
    from ansys.aedt.core.application.analysis import Analysis
    from pyaedt_backend import PyAedtBackend

    desktop = SimpleNamespace(aedt_process_id=57, port=50057, aedt_version_id="2023.1")
    app = SimpleNamespace(
        desktop_class=desktop, design_type="HFSS", setup_names=["S"], get_setups=lambda: ["S"],
        _desktop=Mock(), odesign=Mock(), logger=Mock(), set_custom_hpc_options=Mock(return_value=False),
    )
    # Exercise the installed PyAEDT branch with a mock native design, no AEDT.
    app.analyze_setup = Mock(wraps=Analysis.analyze_setup.__get__(app))
    backend = PyAedtBackend(desktop_factory=lambda **kw: desktop, hfss_factory=lambda **kw: app)
    monkeypatch.setattr("aedt_guard.audit.enforce_analyze", lambda *a, **kw: {"allowed": True})

    async def worker(command, *, pid, port, arguments, timeout):
        assert command == "start_analysis" and timeout is None
        assert resources.resource_status()["running"] == 1
        return backend.execute(server._target(pid, port), command, arguments)

    monkeypatch.setattr(server, "_worker_call", worker)
    result = asyncio.run(server.start_analysis("P", "D", "S", pid=57))
    assert result["started"] and result["native_blocking"] and not result["blocking"]
    assert not result["solver_completion_confirmed"] and not result["convergence_confirmed"]
    app.analyze_setup.assert_called_once_with(name="S", blocking=True, cores=4, tasks=1, use_auto_settings=False)
    app.odesign.Analyze.assert_called_once_with("S")
    assert resources.resource_status()["jobs"] == []


@pytest.mark.parametrize("version,design,setup", [
    ("2023.2", "HFSS", "S"), ("2023.1", "HFSS", "Optimetrics"), ("2023.1", "Other", "S"),
])
def test_native_blocking_does_not_extend_to_other_setups(version, design, setup, monkeypatch):
    from pyaedt_backend import PyAedtBackend

    desktop = SimpleNamespace(aedt_process_id=57, port=50057, aedt_version_id=version)
    app = SimpleNamespace(desktop_class=desktop, design_type=design,
                          get_setups=lambda: ["S"], analyze_setup=Mock(return_value=True))
    backend = PyAedtBackend(desktop_factory=lambda **kw: desktop, hfss_factory=lambda **kw: app)
    monkeypatch.setattr("aedt_guard.audit.enforce_analyze", lambda *a, **kw: {"allowed": True})
    result = backend.execute(server._target(57, None), "start_analysis", {
        "project_name": "P", "design_name": "D", "setup_name": setup,
    })
    assert not result["native_blocking"]
    app.analyze_setup.assert_called_once_with(name=setup, blocking=False)


@pytest.mark.parametrize("status", [{"running": False}, {}, RuntimeError("poll failed")])
def test_blocking_startup_timeout_or_inconclusive_poll_retains_lease(monkeypatch, status):
    monkeypatch.setattr(server, "_worker_call", AsyncMock(side_effect=[{"started": True}, status]))
    result = asyncio.run(server.analyze_design(
        pid=47, project_name="P", design_name="D", blocking=True, blocking_timeout_s=0,
    ))
    assert result["blocking_status"] in {"timed_out", "error"}
    assert resources.resource_status()["jobs"][0]["state"] == "uncertain"


@pytest.mark.parametrize("before_reply", [True, False])
def test_disconnect_does_not_restart_broker_or_free_capacity(monkeypatch, before_reply):
    monkeypatch.setattr(resources.managed, "managed_record", lambda **kw: {"pid": 48, "port": 50048})
    monkeypatch.setattr(server.worker_client, "release_async", AsyncMock(return_value={"released": True}))

    async def exercise():
        entered, reply = asyncio.Event(), asyncio.Event()

        async def worker(command, **kwargs):
            assert command == "analyze_design"
            entered.set()
            await reply.wait()
            return {"started": True}

        monkeypatch.setattr(server, "_worker_call", worker)
        call = asyncio.create_task(server.analyze_design(pid=48, num_tasks=2))
        await asyncio.wait_for(entered.wait(), 2)
        if before_reply:
            await server.release_connection(port=50048)
        reply.set()
        await call
        if not before_reply:
            await server.release_connection(port=50048)

    asyncio.run(exercise())
    assert resources.resource_status()["jobs"][0]["state"] == "uncertain"


def test_direct_timeout_and_wr90_admission(monkeypatch):
    monkeypatch.setattr(server, "_worker_call", AsyncMock(side_effect=WorkerTimeoutError("pending")))
    with pytest.raises(WorkerTimeoutError):
        asyncio.run(server.analyze_design(pid=49))
    assert resources.resource_status()["jobs"][0]["state"] == "uncertain"
    with pytest.raises(resources.ResourceBusy):
        asyncio.run(server.build_wr90_waveguide(pid=49))
    assert server._worker_call.await_count == 1
