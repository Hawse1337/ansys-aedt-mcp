"""Protective-only controls. A ticket is scoped to one native submission."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import psutil

from . import managed
from .memory_pressure import current_hold, event, observe
from . import resources as r


def dedicated(job):
    """Require a positive launch grant and exact owner identities. Never infer from labels."""
    pid, port = job.get("pid"), job.get("port")
    if not pid or not port or os.name != "nt":
        return None
    try:
        from .adoption import _session
        record = managed.managed_record(pid=pid)
        if (not record or record.get("source") != "mcp.launch_aedt"
                or record.get("dedicated") is not True or record.get("verified") is not True
                or record.get("non_graphical") is not True or record.get("port") != port
                or record.get("create_time") != job["target_birth"]):
            return None
        user = psutil.Process().username().casefold()
        session = _session(os.getpid())
        if not user or not session:
            return None
        for process_id, created in [(pid, job["target_birth"]), (job["owner"], job["birth"])]:
            process = psutil.Process(process_id)
            if (process.create_time() != created or process.username().casefold() != user
                    or _session(process_id) != session):
                return None
        return record
    except (psutil.Error, OSError, ValueError):
        return None


def arm(ticket, desktop, project, design, setup):
    """Worker-side fence immediately before a verified, single-setup Analyze."""
    if not ticket:
        return
    from .adoption import solver_running
    from .existing_desktop import _active_selection, _matches, _names

    pid = desktop.aedt_process_id
    with r._transaction(r.resource_directory()) as data:
        job = next((j for j in data["jobs"].values() if j.get("solve_ticket") == ticket), None)
        if not job or job["state"] != "running" or job["pid"] != pid:
            raise r.ResourceBusy("RESOURCE_BUSY: 求解票据已失效")
    try:
        # The broker can normalize p.aedt to p, or the reverse. Validate
        # both names against the same live project without activating it.
        native = desktop.odesktop
        active, selected = _active_selection(native, job["project_name"], job["design_name"])
        attributable = (selected is not None and _matches(active, project)
                        and _names(native.GetProjectList()) == [active.GetName()]
                        and solver_running(native) is False)
    except Exception:
        attributable = False
    sample = r._sample()
    with r._transaction(r.resource_directory()) as data:
        policy = {**r._defaults(sample), **data["policy"]}
        pressure = observe(data, sample, policy)
        paused = policy["paused"] or current_hold(data) or pressure["blocked"]
        for job in data["jobs"].values():
            if job.get("solve_ticket") != ticket or job["state"] != "running":
                continue
            identity = (job["pid"], job["design_name"], job["setup_name"])
            if paused or identity != (pid, design, setup) or job.get("stop_sent"):
                break
            if attributable and dedicated(job):
                job["armed_at"] = time.time()
            else:
                job["stop_unavailable"] = "无法核实单一工程或原生求解状态，仅启用派单保护"
            return
    raise r.ResourceBusy("RESOURCE_BUSY: 派单已暂停或求解票据已变化")


def candidate(data, pressure, *, claim=None):
    if pressure["level"] != "critical" or data["pressure"].get("stopped"):
        return None
    if data.get("claim", {}).get("id") != claim:
        return None
    active = [j for j in data["jobs"].values() if j["state"] != "waiting"]
    eligible = [j for j in active if j["state"] == "running" and j.get("solve_ticket") and dedicated(j)]
    if not eligible:
        return None
    latest = max(eligible, key=lambda j: j.get("armed_at", j["solve_since"]))
    if not latest.get("armed_at") or latest.get("stop_sent"):
        return None
    if any(j is not latest and (r._conflict(j, latest) or j.get("armed_at") == latest["armed_at"])
           for j in active):
        return None
    return latest


def _claimed(data, sample, token):
    claim = data.get("claim")
    if not claim or claim["id"] != token or not 0 <= time.time() - claim["at"] < 15:
        return None
    hold = current_hold(data)
    if not hold or hold["id"] != claim["hold"]:
        return None
    pressure = observe(data, sample, {**r._defaults(sample), **data["policy"]})
    job = candidate(data, pressure, claim=token)
    if job is not None and job["solve_ticket"] == claim["ticket"]:
        return job
    return None


def _dispatch(token):
    from .stop_channel import request_clean_stop

    root = r.resource_directory()
    sample = r._sample()
    with r._transaction(root) as data:
        job = _claimed(data, sample, token)
        if not job:
            return dict(status="refused", message="内存已恢复或任务授权失效")
        target = dict(job, version=dedicated(job)["version"])

    def authorize():
        with r._transaction(root) as data:
            # Lock contention and native checks can outlast a memory spike.
            # Never authorize based on the reading taken before the wait.
            live = {**sample, **r._memory_sample()}
            current = _claimed(data, live, token)
            if not current or any(current.get(k) != target[k] for k in (
                "pid", "port", "target_birth", "owner", "birth", "armed_at",
                "project_name", "design_name", "setup_name",
            )):
                return False
            current["stop_sent"] = True
            current["dispatching"] = token
            lease_id = next(k for k, value in data["jobs"].items() if value is current)
            # Keep durable evidence after release, including across daemon recovery.
            data.setdefault("interrupted", {})[lease_id] = time.time()
            data["pressure"]["stopped"] = True
            event(data, "dispatch", "内存危急，申请安全停止 " + current["label"])
            return True

    return request_clean_stop(target, authorize)


def _run_helper(token):
    # One separate, attach-only interpreter. Never queue behind a blocking
    # Analyze on the primary worker. Timeouts affect only our helper.
    proc = subprocess.run(
        [os.environ.get("AEDT_MCP_PYTHON") or sys.executable, "-B", "-m", "aedt_guard.intervention"],
        cwd=Path(__file__).resolve().parents[1], input=token.encode("ascii"),
        env={**os.environ, "AEDT_RESOURCE_DIR": str(r.resource_directory().resolve()),
             "AEDT_MCP_STATE_DIR": str(managed.state_dir().resolve())},
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    result = json.loads(proc.stdout.split(b"RESOURCE_STOP_RESULT ")[-1].splitlines()[0])
    if result["status"] not in {"requested", "refused", "unknown"} or not isinstance(result["message"], str):
        raise ValueError("invalid control response")
    return result


def protect_resources(reason, duration_s=120, stop_ticket=""):
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 180:
        raise ValueError("请提供 1 至 180 字的暂停原因")
    if type(duration_s) is not int or not 30 <= duration_s <= 600:
        raise ValueError("暂停时间应为 30 至 600 秒")
    if not isinstance(stop_ticket, str) or (stop_ticket and (
            len(stop_ticket) != 32 or any(c not in "0123456789abcdef" for c in stop_ticket))):
        raise ValueError("请使用 get_resource_status 返回的完整停算票据")
    root = r.resource_directory()
    reason = " ".join(reason.split())
    sample = r._sample()
    with r._transaction(root) as data:
        prior = current_hold(data)
        end = time.time() + duration_s
        if not prior or (not data.get("claim") and end > prior["until"]):
            data["ai_hold"] = dict(id=uuid4().hex, reason=reason, until=end)
        event(data, "held", "AI 临时暂停派单 · " + reason)
        state = r._snapshot(data, sample)
        if not stop_ticket:
            return dict(state, intervention=dict(status="held", message="已临时暂停派单"))
        if (state["eligible_stop"] or {}).get("ticket") != stop_ticket:
            message = "未达实测危险线、已发出请求或不再是本人最新专用求解，仅暂停派单"
            event(data, "refused", message)
            return dict(state, events=data["events"], intervention=dict(status="refused", message=message))
        token = uuid4().hex
        data["claim"] = dict(id=token, at=time.time(), ticket=stop_ticket, hold=data["ai_hold"]["id"])
    try:
        result = _run_helper(token)
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
        result = dict(status="unknown", message="控制通道超时或异常，请核实实际求解状态")
    with r._transaction(root) as data:
        r.retire_claim(data, token)
        event(data, result["status"], result["message"])
    return dict(r.resource_status(), intervention=result)


if __name__ == "__main__":
    response = _dispatch(sys.stdin.read(33))
    print("RESOURCE_STOP_RESULT " + json.dumps(response), flush=True)
