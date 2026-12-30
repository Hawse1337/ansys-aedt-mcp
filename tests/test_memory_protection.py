"""No real process control, swaps, load generation or connections to AEDT."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import mcp_server
from aedt_guard import intervention as control, resources as r
from aedt_guard.sim import CampaignRunner
from aedt_guard.worker_adapter import GuardedAdapter


@pytest.fixture()
def machine(monkeypatch):
    info = dict(physical_cores=32, logical_cores=32, cpu_percent=0,
                total_memory_gb=100, available_memory_gb=90)
    monkeypatch.setattr(r, "_sample", lambda: info.copy())
    monkeypatch.setattr(r, "_memory_sample", lambda: info.copy())
    monkeypatch.setattr(r, "_rss", lambda pid: 0)
    monkeypatch.setattr(r, "_birth", lambda pid: 44.)
    monkeypatch.setattr(r.managed, "managed_record", lambda **kw: None)
    monkeypatch.setattr(r.Lease, "monitor", lambda self: self)
    r.update_policy(dict(enabled=True, max_parallel=4, cores_per_job=6,
                         job_memory_gb=12, reserve_memory_gb=8))
    return info


def lease(pid):
    return r.Lease("solve", pid=pid, port=50000 + pid, timeout_s=0).acquire()


def desktop(pid, *, busy=False, projects=("p",), path=None):
    design = SimpleNamespace(GetName=lambda: "HFSS;d")
    project = SimpleNamespace(GetName=lambda: "p", GetActiveDesign=lambda: design,
                              GetPath=lambda: str(path))
    return SimpleNamespace(aedt_process_id=pid, odesktop=SimpleNamespace(
        AreThereSimulationsRunning=lambda: busy, GetActiveProject=lambda: project,
        GetProjectList=lambda: projects))


def start(pid):
    item = lease(pid)
    ticket = item.begin_solve("p", "d", "s")
    control.arm(ticket, desktop(pid), "p", "d", "s")
    return item, ticket


@pytest.fixture()
def dedicated(machine, monkeypatch):
    from aedt_guard import stop_channel
    monkeypatch.setattr(control, "dedicated", lambda job: {"version": "2023.1"})
    monkeypatch.setattr(control, "_run_helper", control._dispatch)

    def fake_stop(job, authorize):
        assert authorize() is True
        assert authorize() is False
        return dict(status="requested", message="mock")
    monkeypatch.setattr(stop_channel, "request_clean_stop", fake_stop)
    return machine


def test_danger_depends_on_measured_commit_not_operator_policy(machine):
    r.update_policy({"reserve_memory_gb": 70})
    machine.update(commit_available_gb=50)
    state = r.resource_status()
    assert state["memory_pressure"]["level"] == "watch"
    assert state["available_slots"] == 0
    machine.update(commit_available_gb=3.9)
    state = r.resource_status()
    assert state["memory_pressure"]["level"] == "critical"
    assert not state["eligible_stop"]
    with pytest.raises(r.ResourceBusy, match="内存"):
        lease(1)


def test_forecast_stops_admission_not_solver_and_recovers_after_stability(dedicated, monkeypatch):
    item, ticket = start(1)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    now += 2
    dedicated.update(available_memory_gb=55)
    state = r.resource_status()
    assert state["memory_pressure"]["level"] == "watch"
    assert not state["eligible_stop"] and not state["available_slots"]
    assert state["memory_pressure"]["drop_gb_s"] > 10
    assert state["memory_pressure"]["projected_available_gb"] == 0
    with pytest.raises(r.ResourceBusy):
        lease(2)
    now += 2
    dedicated.update(available_memory_gb=95)
    assert r.resource_status()["memory_pressure"]["level"] == "recovering"
    now += 14
    assert r.resource_status()["available_slots"] == 0
    now += 1
    assert r.resource_status()["available_slots"] > 0
    assert not item.finish_solve()
    item.release()


def test_cautious_limits_only_automatic_cores(machine):
    machine.update(available_memory_gb=24)
    auto = lease(1)
    assert auto.cores == 3
    auto.release()
    fixed = r.Lease("fixed", pid=1, cores=5, timeout_s=0).acquire()
    assert fixed.cores == 5
    fixed.release()


def test_protective_hold_only_operator_can_clear_current_id(machine, monkeypatch):
    first = lease(1)
    before = r.resource_status()["policy"]
    state = asyncio.run(mcp_server.protect_resources("declining", duration_s=60))
    assert state["intervention"]["status"] == "held"
    assert state["policy"] == before and state["running"] == 1
    assert state["ai_hold"]["remaining_s"] == 60
    with pytest.raises(r.ResourceBusy, match="AI"):
        lease(2)
    with pytest.raises(r.ResourceBusy):
        first.begin_solve("p", "d", "s")
    later = control.protect_resources("new", duration_s=90)
    with pytest.raises(ValueError):
        r.clear_ai_hold(state["ai_hold"]["id"])
    r.update_policy({"paused": True})
    assert r.clear_ai_hold(later["ai_hold"]["id"])["available_slots"] == 0
    r.update_policy({"paused": False})
    assert r.resource_status()["available_slots"] > 0
    control.protect_resources("test", duration_s=60)
    control.protect_resources("short", duration_s=30)
    future = time.time() + 61
    monkeypatch.setattr(time, "time", lambda: future)
    state = r.resource_status()
    assert state["ai_hold"] is None and state["events"][-1]["action"] == "expired"
    first.release()


@pytest.mark.parametrize("args", [(" ",), ("x", 29), ("x", 601), ("x", True), ("x", 35, "pid:1")])
def test_bad_request_does_not_mutate(machine, args):
    with pytest.raises(ValueError):
        control.protect_resources(*args)
    assert r.resource_status()["ai_hold"] is None


def test_critical_requires_latest_single_use_ticket(dedicated):
    a, old = start(1)
    b, current = start(2)
    assert r.resource_status()["eligible_stop"] is None
    dedicated.update(available_memory_gb=2)
    assert r.resource_status()["eligible_stop"]["ticket"] == current
    assert control.protect_resources("test", stop_ticket=old)["intervention"]["status"] == "refused"
    result = control.protect_resources("test", stop_ticket=current)
    assert result["intervention"]["status"] == "requested"
    assert result["running"] == 2 and result["eligible_stop"] is None
    assert control.protect_resources("test", stop_ticket=current)["intervention"]["status"] == "refused"
    assert b.finish_solve()
    with pytest.raises(r.MemoryStop):
        b.begin_solve("p", "d", "second")
    b.release()
    assert not r.resource_status()["eligible_stop"]  # no cascading stops
    assert not a.finish_solve()
    a.release()


@pytest.mark.parametrize("condition", ["memory", "manual", "expired", "ended", "changed_owner", "after_lock"])
def test_last_moment_revocation(dedicated, monkeypatch, condition):
    from aedt_guard import stop_channel
    item, ticket = start(1)
    dedicated.update(available_memory_gb=2)

    def revoke(job, authorize):
        if condition == "memory":
            dedicated.update(available_memory_gb=60)
        elif condition == "after_lock":
            monkeypatch.setattr(r, "_memory_sample", lambda: dict(available_memory_gb=70))
        elif condition == "manual":
            r.clear_ai_hold(r.resource_status()["ai_hold"]["id"])
        elif condition == "expired":
            now = time.time()
            monkeypatch.setattr(time, "time", lambda: now + 16)
        elif condition == "ended":
            item.finish_solve()
        else:
            monkeypatch.setattr(control, "dedicated", lambda job: None)
        assert authorize() is False
        return dict(status="refused", message="conditions changed")

    monkeypatch.setattr(stop_channel, "request_clean_stop", revoke)
    assert control.protect_resources("hold", stop_ticket=ticket)["intervention"]["status"] == "refused"
    assert not item.finish_solve()
    item.release()


@pytest.mark.parametrize("invalid", ["borrowed", "unverified", "gui", "other_user", "different_owner",
                                     "reused", "session", "legacy", "port"])
def test_never_borrow_or_cross_users(machine, monkeypatch, invalid):
    from aedt_guard import adoption
    monkeypatch.setattr(control, "os", SimpleNamespace(name="nt", getpid=lambda: 100))
    record = dict(source="mcp.launch_aedt", dedicated=True, verified=True, create_time=44.,
                  non_graphical=True, port=50001)
    user, session = {}, {}
    monkeypatch.setattr(adoption, "_session", lambda pid: session.get(pid, 2))
    monkeypatch.setattr(r.managed, "managed_record", lambda **kw: record)
    monkeypatch.setattr(control.psutil, "Process", lambda pid=None: SimpleNamespace(
        username=lambda: user.get(pid, "me"), create_time=lambda: 44.))
    job = dict(pid=1, port=50001, target_birth=44., owner=99, birth=44.)
    assert control.dedicated(job) == record
    if invalid == "borrowed":
        record.update(source="operator.adopted")
    elif invalid == "unverified":
        record.update(verified=False)
    elif invalid == "gui":
        record.update(non_graphical=False)
    elif invalid == "other_user":
        user[1] = "other"
    elif invalid == "different_owner":
        user[99] = "other"
    elif invalid == "session":
        session[99] = 3
    elif invalid == "reused":
        job["target_birth"] = 44.5
    elif invalid == "port":
        record["port"] = 50002
    else:
        del record["dedicated"]
    assert control.dedicated(job) is None


def test_normalization_and_ownership_fence(dedicated, tmp_path):
    item = lease(1)
    ticket = item.begin_solve(str(tmp_path / "p.aedt"), "d", "s")
    for wrong in (desktop(1, path=tmp_path.parent), desktop(1, path=tmp_path, busy=True),
                  desktop(1, path=tmp_path, projects=("p", "another"))):
        control.arm(ticket, wrong, "p", "d", "s")
        with r._transaction(item.root) as data:
            assert "armed_at" not in data["jobs"][item.id]
    control.arm(ticket, desktop(1, path=tmp_path), "p", "d", "s")
    dedicated.update(available_memory_gb=2)
    assert r.resource_status()["eligible_stop"]["ticket"] == ticket
    item.release(uncertain=True)
    assert r.resource_status()["eligible_stop"] is None


@pytest.mark.parametrize("blocking", [True, False])
def test_guarded_stop_never_finalizes_or_starts_extra_setup(dedicated, tmp_path, blocking):
    calls, stages = [], []

    class Worker:
        def execute(self, target, command, args, **kw):
            calls.append(command)
            if command == "preflight_design":
                return dict(validation_passed=True)
            if command == "analyze_design":
                ticket = args["_resource_ticket"]
                control.arm(ticket, desktop(1), "p", "d", "s")
                dedicated.update(available_memory_gb=2)
                assert control.protect_resources("test", stop_ticket=ticket)["intervention"]["status"] == "requested"
                return dict(started=True, native_blocking=blocking)
            assert command == "analysis_status"
            return dict(running=False)

    adapter = GuardedAdapter(pid=1, port=None, project_name="p", design_name="d",
                             setup_name="s", cuts=[], worker_timeout=1, client=Worker(), extra_setups=["extra"])
    runner = CampaignRunner(adapter=adapter, spec={}, run_id="test", artifact_dir=tmp_path,
                            store=SimpleNamespace(set_status=lambda *a, **kw: stages.append(kw)),
                            timeout_s=0)
    assert runner.run() == "FAILED"
    assert json.loads(stages[-1]["notes"])[-1]["reason_code"] == "MEMORY_PROTECTION_STOP"
    assert calls.count("analyze_design") == 1 and "finalize_solve" not in calls
    assert not r.resource_status()["jobs"]

    def get_run(_):
        return {"notes": stages[-1]["notes"]}

    runner.store.get_run = get_run
    assert runner.resume("SOLVING") == "FAILED"
    assert json.loads(stages[-1]["notes"])[-1]["reason_code"] == "MEMORY_PROTECTION_STOP"
    assert "finalize_solve" not in calls


def test_last_dispatch_check_prevents_late_analyze(dedicated):
    item = lease(1)
    ticket = item.begin_solve("p", "d", "s")
    dedicated.update(available_memory_gb=2)
    with pytest.raises(r.ResourceBusy):
        control.arm(ticket, desktop(1), "p", "d", "s")
    assert not r.resource_status()["eligible_stop"]
    item.release()


def test_declined_native_dispatch_never_consumes_budget(machine, tmp_path):
    from worker_client import WorkerRemoteError
    log = []

    class Worker:
        def execute(self, target, command, args, **kw):
            if command == "preflight_design":
                return dict(validation_passed=True)
            raise WorkerRemoteError("backend_error", "RESOURCE_BUSY: delayed validation")

    adapter = GuardedAdapter(pid=1, port=None, project_name="p", design_name="d",
                             setup_name="s", cuts=[], worker_timeout=1, client=Worker())
    runner = CampaignRunner(adapter=adapter, spec={}, run_id="test", artifact_dir=tmp_path,
                            store=SimpleNamespace(set_status=lambda *a, **kw: log.append(kw)), timeout_s=0)
    assert runner.run() == "FAILED"
    last = json.loads(log[-1]["notes"])[-1]
    assert last["submitted"] is False and last["reason_code"] == "RESOURCE_BUSY"
    assert not r.resource_status()["jobs"]


def test_control_timeout_keeps_exclusivity_until_idle(dedicated, monkeypatch):
    from aedt_guard import stop_channel
    import subprocess
    item, ticket = start(1)
    dedicated.update(available_memory_gb=2)

    def during_stop(job, authorize):
        assert authorize() is True
        assert item.finish_solve()
        item.release()
        assert r.resource_status()["jobs"][0]["state"] == "uncertain"
        raise subprocess.TimeoutExpired("helper", 15)

    monkeypatch.setattr(stop_channel, "request_clean_stop", during_stop)
    result = control.protect_resources("test", stop_ticket=ticket)
    assert result["intervention"]["status"] == "unknown"
    assert not result["jobs"]
    assert r.was_interrupted(item.id)


def test_helper_without_claim_never_attaches(machine):
    assert control._run_helper("0" * 32)["status"] == "refused"


@pytest.mark.parametrize("notes", ["invalid", "{}", '[{"resource_allocation":{"ticket":"test","ledger_id":"changed"}}]'])
def test_recovery_needs_readable_original_ledger(machine, tmp_path, notes):
    log = []
    store = SimpleNamespace(get_run=lambda _: {"notes": notes}, set_status=lambda *a, **kw: log.append(kw))
    runner = CampaignRunner(adapter=object(), spec={}, run_id="test", artifact_dir=tmp_path, store=store)
    assert runner.resume("SOLVING") == "RECOVERY_REQUIRED"
    assert json.loads(log[-1]["notes"])[-1]["reason_code"] == "INTERRUPTION_UNCONFIRMED"


@pytest.mark.parametrize("critical", [False, True])
def test_memory_protection_blocks_legacy_abort(machine, monkeypatch, critical):
    if critical:
        machine.update(available_memory_gb=2)
    else:
        control.protect_resources("hold")
    monkeypatch.setattr(mcp_server, "_worker_call", lambda *a, **kw: pytest.fail("unsafe fallback"))
    with pytest.raises(ValueError, match="protect_resources"):
        asyncio.run(mcp_server.abort_analysis("p", "d", pid=1))


def test_debug_does_not_expose_stop(machine, monkeypatch):
    monkeypatch.setattr(mcp_server.mcp, "operator_debug", True)
    assert "protect_resources" not in {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
