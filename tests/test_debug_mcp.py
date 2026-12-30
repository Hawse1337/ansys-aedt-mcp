import asyncio
from pathlib import Path

import pytest

import aedt_debug_mode
import mcp_server


@pytest.fixture
def debug_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "isolated-state"))
    monkeypatch.setattr(mcp_server.mcp, "operator_debug", True)
    monkeypatch.setattr(mcp_server.managed_sessions, "is_managed", lambda **target: target in ({"pid": 17}, {"port": 51017}))
    return mcp_server.mcp


def test_debug_catalog_and_target_isolation(debug_endpoint, tmp_path, monkeypatch):
    aedt_debug_mode.set_debug_mode(True)
    commands = []

    async def worker(target, command, arguments, timeout=None):
        commands.append((target.key, command, arguments))
        return {"ok": True}

    def own_sessions(*, prune_dead):
        assert not prune_dead
        return [{"pid": 17, "port": 51017, "verified": True}, {"pid": 18, "verified": False}]

    def unexpected_discovery():
        pytest.fail("the debug endpoint must not perform global session discovery")

    monkeypatch.setattr(mcp_server.worker_client, "execute_async", worker)
    monkeypatch.setattr(mcp_server.managed_sessions, "list_managed", own_sessions)
    monkeypatch.setattr(mcp_server.session_discovery, "list_sessions", unexpected_discovery)

    async def exercise():
        names = {tool.name for tool in await debug_endpoint.list_tools()}
        assert {"guard_status", "open_project", "start_analysis", "maxwell_create_setup", "export_saved_fields"} <= names
        assert not names & {"run_python_code", "run_approved_builder", "request_builder_approval", "clear_stale_lock", "submit_guarded_run"}
        status = await mcp_server.guard_status()
        assert [session["pid"] for session in status["sessions"]] == [17]
        assert status["sessions"][0]["listening_ports"] == [51017]
        assert "builders" not in status
        with pytest.raises(ValueError, match="unavailable"):
            await debug_endpoint.call_tool("clear_stale_lock", {})
        for foreign_target in ({"pid": 18}, {"port": 51018}):
            with pytest.raises(ValueError, match="not launched"):
                await debug_endpoint.call_tool("abort_analysis", foreign_target)
        with pytest.raises(ValueError, match="inside"):
            await debug_endpoint.call_tool("open_project", {"pid": 17, "project_path": str(tmp_path / "outside.aedt")})
        with pytest.raises(ValueError, match="inside"):
            await debug_endpoint.call_tool("export_saved_fields", {"pid": 17, "points_file": "../outside.pts"})
        await debug_endpoint.call_tool("open_project", {"pid": 17, "project_path": "copied.aedt"})

    asyncio.run(exercise())
    assert commands[0][:2] == ("pid:17", "open_project")
    assert Path(commands[0][2]["project_path"]) == aedt_debug_mode.debug_workspace() / "copied.aedt"
    assert len(commands) == 1


def test_disabling_admission_keeps_an_accepted_analysis_running(debug_endpoint, monkeypatch, idle_test_machine):
    # This tests the debug switch after admission. A busy host must not
    # prevent the simulated worker from ever reaching its synchronization point.
    aedt_debug_mode.set_debug_mode(True)

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def solve(target, command, arguments, timeout=None):
            assert command == "analyze_design"
            assert "run_token" not in arguments
            entered.set()
            await release.wait()
            return {"submitted": True}

        monkeypatch.setattr(mcp_server.worker_client, "execute_async", solve)
        accepted = asyncio.create_task(debug_endpoint.call_tool("analyze_design", {"pid": 17}))
        await asyncio.wait_for(entered.wait(), timeout=3)
        try:
            aedt_debug_mode.set_debug_mode(False)
            assert not (await mcp_server.guard_status())["debug_enabled"]
            with pytest.raises(ValueError, match="off"):
                await debug_endpoint.call_tool("analyze_design", {"pid": 17})
            assert not accepted.done()
        finally:
            release.set()
        await asyncio.wait_for(accepted, timeout=3)

    asyncio.run(exercise())


def test_debug_launch_and_implicit_outputs_use_local_alternatives(debug_endpoint, monkeypatch):
    aedt_debug_mode.set_debug_mode(True)
    monkeypatch.setenv("AEDT_VERSION", "2023.1")
    launches = []
    commands = []

    def launch(**arguments):
        launches.append(arguments)
        return {"pid": 17, "port": 51017}

    async def worker(target, command, arguments, timeout=None):
        commands.append((command, arguments))
        return {"ok": True}

    monkeypatch.setattr(mcp_server.aedt_launcher, "launch", launch)
    monkeypatch.setattr(mcp_server.managed_sessions, "record_launch", lambda **record: None)
    monkeypatch.setattr(mcp_server.managed_sessions, "mark_verified", lambda **record: True)
    monkeypatch.setattr(mcp_server.worker_client, "execute_async", worker)

    async def exercise():
        await debug_endpoint.call_tool("launch_aedt", {"application": "Hfss"})
        await debug_endpoint.call_tool("build_wr90_waveguide", {"pid": 17, "solve": False})
        await debug_endpoint.call_tool("export_config", {"pid": 17, "output": "config.txt"})
        with pytest.raises(ValueError, match="explicit .aedt file"):
            await debug_endpoint.call_tool("save_project", {"pid": 17, "save_as": "exports"})

    asyncio.run(exercise())
    assert launches[0]["version"] == "2023.1"
    assert commands[0][0] == "create_design"
    workspace = aedt_debug_mode.debug_workspace()
    project = Path(commands[0][1]["project_name"])
    assert project.parent == workspace and project.suffix == ".aedt"
    assert Path(commands[1][1]["output_dir"]) == workspace / "WR90_Waveguide"
    assert Path(commands[2][1]["output"]) == workspace / "config.json"
