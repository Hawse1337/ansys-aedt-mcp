"""Resource controller, including independent OS writers. No AEDT or network."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from aedt_guard import resources as r
from aedt_guard.sim import CampaignRunner
from aedt_guard.worker_adapter import GuardedAdapter
from aedt_target import AedtTarget
from pyaedt_backend import PyAedtBackend, BackendCommandError


@pytest.fixture
def machine(monkeypatch):
    info = dict(physical_cores=16, logical_cores=32, cpu_percent=0,
                total_memory_gb=64, available_memory_gb=60)
    monkeypatch.setattr(r, "_sample", lambda: info.copy())
    monkeypatch.setattr(r.managed, "managed_record", lambda **kw: None)
    monkeypatch.setattr(r, "_rss", lambda pid: 0)
    return info


def ticket(pid=71, **kw):
    return r.Lease("solve", pid=pid, timeout_s=0, **kw).acquire()


def parallel(**changes):
    return r.update_policy({**dict(enabled=True, max_parallel=3, cores_per_job=6,
                                   cpu_limit_percent=75, reserve_memory_gb=8, job_memory_gb=12),
                            **changes})


def test_serial_default_and_live_reconfiguration(machine):
    assert not r.resource_status()["policy"]["enabled"]
    first = ticket()
    with pytest.raises(r.ResourceBusy):
        ticket(72)
    parallel()
    second = ticket(72)
    assert r.resource_status()["reserved_cores"] == first.cores + second.cores
    state = r.update_policy({"paused": True, "max_parallel": 1})
    assert state["running"] == 2 and state["available_slots"] == 0
    first.release()
    second.release()
    with pytest.raises(r.ResourceBusy):
        ticket()
    r.update_policy({"paused": False})
    ticket().release()


def test_cpu_memory_headroom_and_explicit_requests(machine):
    parallel()
    assert r.resource_status()["available_slots"] == 2
    machine["cpu_percent"] = 76
    with pytest.raises(r.ResourceBusy, match="CPU"):
        ticket()
    machine["cpu_percent"] = 50
    with pytest.raises(r.ResourceBusy, match="CPU"):
        ticket(cores=5)
    first = ticket()
    assert first.cores == 4
    with pytest.raises(r.ResourceBusy):
        ticket(72)
    first.release()
    machine.update(cpu_percent=0, available_memory_gb=25)
    with pytest.raises(r.ResourceBusy, match="内存"):
        ticket(memory_gb=20)
    first = ticket(memory_gb=1)
    assert first.memory_gb == 12
    with pytest.raises(r.ResourceBusy, match="内存"):
        ticket(72)
    first.release()
    assert r.resource_status()["available_slots"] == 1


@pytest.mark.parametrize("change", [{"cpu_limit_percent":0},{"enabled":1},{"paused":"false"},
                                    {"max_parallel":False},{"job_memory_gb":float("nan")},
                                    {"cores_per_job":17},{"reserve_memory_gb":60},{"override":True}])
def test_invalid_policy_is_atomic(machine, change):
    prior = parallel()["policy"]
    with pytest.raises(ValueError):
        r.update_policy(change)
    assert r.resource_status()["policy"] == prior


def test_aliases_output_exclusion_and_unknown_lifetime(machine, monkeypatch):
    parallel()
    monkeypatch.setattr(r, "_birth", lambda pid: 4 if pid == 71 else 5)
    monkeypatch.setattr(r.managed, "managed_record", lambda **kw: (
        {"pid":71, "port":50051} if kw.get("pid")==71 or kw.get("port")==50051 else None))
    first = ticket(key="dir1")
    for other in ({"pid":72,"key":"dir1"}, {"pid":None,"port":50051}, {"pid":71}):
        with pytest.raises(r.ResourceBusy):
            ticket(**other)
    first.release(uncertain=True)
    assert r.resource_status()["jobs"][0]["state"] == "uncertain"
    monkeypatch.setattr(r, "_birth", lambda pid: 9)
    assert r.resource_status()["running"] == 0
    second = ticket()
    first.release()
    assert r.resource_status()["jobs"][0]["id"] == second.id
    second.release()


def test_cancel_waiter_and_resume(machine):
    async def scenario():
        parallel(paused=True)
        task = asyncio.create_task(r.acquire_async("waiting",pid=71, timeout_s=10))
        for _ in range(100):
            if r.resource_status()["waiting"]:
                break
            await asyncio.sleep(.02)
        assert r.resource_status()["waiting"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert r.resource_status()["jobs"] == []
        r.update_policy({"paused":False})
        t = await r.acquire_async("another",pid=71,timeout_s=0)
        t.release()
    asyncio.run(scenario())


def test_multi_process_reservations(machine):
    parallel(max_parallel=2, cores_per_job=3)
    child = """
import sys,time
from aedt_guard import resources as r
r._sample=lambda:dict(physical_cores=16,logical_cores=32,cpu_percent=0,total_memory_gb=64,available_memory_gb=60)
try:
    t=r.Lease("child",pid=int(sys.argv[1]),timeout_s=0).acquire()
except r.ResourceBusy:
    print("busy",flush=True)
else:
    print("running",flush=True)
    sys.stdin.readline()
    t.release()
"""
    procs = [subprocess.Popen([sys.executable, "-B", "-c", child, str(i+20000)],
                              cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) for i in range(5)]
    try:
        answers = [p.stdout.readline().strip() for p in procs]
        assert answers.count("running") == 2
        assert answers.count("busy") == 3
        assert r.resource_status()["running"] == 2
    finally:
        for p in procs:
            p.stdin.close()
        for p in procs:
            p.wait(timeout=20)
    assert r.resource_status()["jobs"] == []


def test_partial_core_is_not_a_free_physical_core(machine):
    parallel()
    machine["cpu_percent"] = 74.9
    assert r.resource_status()["available_slots"] == 0
    with pytest.raises(r.ResourceBusy, match="CPU"):
        ticket()


def test_flexible_waiter_keeps_priority_and_live_estimate(machine):
    parallel(paused=True)
    first = r.Lease("first", pid=71, core_cap=3)
    second = r.Lease("second", pid=72, cores=2)
    assert not first._try()
    machine["cpu_percent"] = 60
    r.update_policy({"paused": False, "job_memory_gb": 8})
    assert not second._try()
    rows = r.resource_status()["jobs"]
    assert rows[0]["cores"] == 2 and rows[0]["memory_gb"] == 8
    assert "先到" in rows[1]["wait_reason"]
    assert first._try() and first.cores == 2
    assert "CPU" in r.resource_status()["jobs"][1]["wait_reason"]
    first.release()
    assert second._try()
    second.release()


def test_skip_ineligible_waiter_without_repeated_rss_checks(machine, monkeypatch):
    parallel()
    first = ticket(71, cores=2)
    blocked = [r.Lease("blocked", pid=71, cores=2) for _ in range(10)]
    for task in blocked:
        assert not task._try()
    calls = []
    monkeypatch.setattr(r, "_rss", lambda pid: calls.append(pid) or 0)
    assert "会话" in r.resource_status()["jobs"][-1]["wait_reason"]
    assert calls == [71]
    calls.clear()
    another = ticket(72, cores=2)
    assert calls == [71, 72]
    first.release()
    another.release()
    for task in blocked:
        task.release()


@pytest.mark.parametrize("enabled,load,overrides,expected", [
    (False, 0, {}, 1),
    (True, 0, {}, 6),
    (True, 60, {}, 2),
    (True, 0, {"num_tasks": 1}, 6),
    (True, 0, {"num_cores": 1}, 1),
    (True, 60, {"num_cores": 4}, None),
])
def test_serial_core_admission(machine, enabled, load, overrides, expected):
    from aedt_guard import resolve_solver_settings

    parallel(enabled=enabled)
    machine["cpu_percent"] = load
    settings = resolve_solver_settings({}, frequency_distribution="serial", **overrides)
    adapter = GuardedAdapter(pid=71, port=None, project_name="p", design_name="d",
                             setup_name="s", cuts=[], worker_timeout=1, solver_settings=settings)
    if expected is None:
        with pytest.raises(r.ResourceBusy, match="CPU"):
            adapter.reserve_resources({}, "r", 0)
        assert not r.resource_status()["jobs"]
        return
    lease = adapter.reserve_resources({}, "r", 0)
    try:
        assert lease.cores == expected == r.resource_status()["reserved_cores"]
        actual = adapter.solver_settings
        assert actual["frequency_distribution"] == "serial"
        assert actual["effective"] == dict(num_cores=expected, num_tasks=1, num_gpus=0)
        assert actual["requested"]["num_cores"] == overrides.get("num_cores")
    finally:
        lease.release()


def test_serial_waiter_rechecks_policy_when_admitted(machine):
    parallel(paused=True)
    job = r.Lease("auto serial", pid=71, single_core_when_disabled=True)
    assert not job._try()
    assert r.resource_status()["jobs"][0]["cores"] == 6
    updated = r.update_policy({"enabled": False, "paused": False})
    assert updated["jobs"][0]["cores"] == 1
    assert job._try() and job.cores == 1
    job.release()


def test_guarded_solver_policy_and_resource_failure(machine, tmp_path):
    calls = []
    class Worker:
        def execute(self,target,command,args,**kw):
            calls.append((command,args))
            return {"started":True, "native_blocking":True}
    adapter = GuardedAdapter(pid=71,port=None,project_name="x",design_name="d",
                             setup_name="s",cuts=[],worker_timeout=1,client=Worker())
    parallel()
    spec = {"execution_policy":{"max_total_cores":3, "estimated_memory_gb":20}}
    lease = adapter.reserve_resources(spec, "test", 0)
    assert lease.cores == 3 and lease.memory_gb == 20
    adapter.submit()
    assert calls[-1][1]["num_cores"] == 3 and calls[-1][1]["num_tasks"] == 1
    assert calls[-1][1]["use_auto_settings"] is False
    lease.release()
    r.update_policy({"paused":True})
    actions=[]
    runner=CampaignRunner(adapter=adapter, spec=spec, run_id="test", artifact_dir=tmp_path,
                          store=SimpleNamespace(set_status=lambda *a, **k:actions.append(k)),timeout_s=0)
    assert runner.run() == "FAILED" and len(calls)==1
    record=json.loads(actions[-1]["notes"])[-1]
    assert record["submitted"] is False and record["reason_code"]=="RESOURCE_BUSY"


@pytest.mark.parametrize("extra", [False, True])
def test_rejected_submission_does_not_finalize_old_data(machine, tmp_path, extra):
    calls = []

    class Worker:
        def execute(self, target, command, args, **kw):
            calls.append(command)
            if command == "preflight_design":
                return {"validation_passed": True}
            if command == "analyze_design":
                if extra and args["setup_name"] == "main":
                    return {"started": True, "native_blocking": True}
                return {"started": False}
            raise AssertionError(command)

    adapter = GuardedAdapter(pid=71, port=None, project_name="x", design_name="d",
                             setup_name="main", cuts=[], worker_timeout=1, client=Worker(),
                             extra_setups=["second"] if extra else [])
    runner = CampaignRunner(adapter=adapter, spec={}, run_id="test", artifact_dir=tmp_path,
                            store=SimpleNamespace(set_status=lambda *a, **k: None), timeout_s=1)
    assert runner.run() == "FAILED"
    assert calls == ["preflight_design"] + ["analyze_design"] * (1 + extra)
    assert not r.resource_status()["jobs"]


@pytest.mark.parametrize("activity", [None, 0, "idle"])
def test_invalid_activity_cannot_release_a_solve(machine, monkeypatch, activity):
    adapter = GuardedAdapter(pid=71, port=None, project_name="x", design_name="d",
                             setup_name="s", cuts=[], worker_timeout=1)
    monkeypatch.setattr(adapter, "_call", lambda *args: {"running": activity})
    adapter.solve_in_flight = True
    with pytest.raises(RuntimeError, match="activity"):
        adapter.wait(0, .01)
    with pytest.raises(RuntimeError, match="activity"):
        adapter.wait_setup("second", 0, .01)
    assert adapter.solve_in_flight


@pytest.mark.parametrize("message,uncertain", [
    ("E_UNGUARDED_ANALYZE: invalid_run_token: expired", False),
    ("desktop stopped responding after submission", True),
])
def test_only_definite_pre_dispatch_denial_clears_flight_flag(machine, message, uncertain):
    from worker_client import WorkerRemoteError

    class Worker:
        def execute(self, target, command, args, **kwargs):
            raise WorkerRemoteError("invalid_command", message)

    adapter = GuardedAdapter(pid=71, port=None, project_name="x", design_name="d",
                             setup_name="s", cuts=[], worker_timeout=1, client=Worker())
    with pytest.raises(WorkerRemoteError):
        adapter.submit()
    assert adapter.solve_in_flight is uncertain


def test_expected_path_cannot_close_a_different_project(tmp_path):
    closed=[]
    desktop = SimpleNamespace(aedt_version_id="2023.1",project_list=["model"],
         project_path=lambda name:str(tmp_path/"other"),
         odesktop=SimpleNamespace(CloseProjectNoForce=closed.append))
    args = {"project_names":["model"],"expected_project_paths":{"model":str(tmp_path/"model.aedt")}}
    with pytest.raises(BackendCommandError, match="path"):
        PyAedtBackend._close_projects(SimpleNamespace(_apps={}), desktop, AedtTarget("pid",71), args)
    assert not closed
    desktop.project_path = lambda name:str(tmp_path)
    desktop.odesktop.CloseProjectNoForce=desktop.project_list.remove
    assert PyAedtBackend._close_projects(SimpleNamespace(_apps={}), desktop, AedtTarget("pid",71), args)["closed"]==["model"]
