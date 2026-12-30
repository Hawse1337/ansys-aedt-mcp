"""Machine-load admission for cooperating guard processes sharing a state directory.

Allocations reserve capacity. Only an explicit, freshly authorized emergency
request can ask a dedicated session for a clean stop. No process is killed.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from uuid import uuid4

import psutil

from guard_file_lock import file_lock
from . import managed
from .memory_pressure import commit_headroom, current_hold, event, observe

_GIB = 1024 ** 3
_RANGES = {
    "max_parallel": (1, 64, int),
    "cpu_limit_percent": (10, 100, int),
    "reserve_memory_gb": (0, 65536, float),
    "job_memory_gb": (0.5, 65536, float),
    "cores_per_job": (1, 4096, int),
}


class ResourceBusy(RuntimeError):
    """No admission. No worker was submitted."""


class MemoryStop(RuntimeError):
    """Do not accept or retry a solve interrupted by a memory stop request."""


def resource_directory() -> Path:
    custom = os.environ.get("AEDT_RESOURCE_DIR")
    return Path(custom).expanduser() if custom else managed.state_dir() / "resources"


def _memory_sample():
    """Read only non-blocking memory counters for the final authorization gate."""
    vm = psutil.virtual_memory()
    if not 0 <= vm.available <= vm.total or not vm.total:
        raise RuntimeError("资源采样失败，暂停新任务")
    return dict(total_memory_gb=vm.total / _GIB, available_memory_gb=vm.available / _GIB,
                commit_available_gb=commit_headroom())


def _sample():
    logical = psutil.cpu_count() or os.cpu_count() or 1
    physical = psutil.cpu_count(logical=False) or logical
    cpu = psutil.cpu_percent(interval=0.12)
    if not 0 <= cpu <= 100:
        raise RuntimeError("资源采样失败，暂停新任务")
    return dict(physical_cores=physical, logical_cores=logical, cpu_percent=cpu, **_memory_sample())


def _defaults(sample):
    ram = sample["total_memory_gb"]
    return dict(enabled=False, paused=False, max_parallel=2, cpu_limit_percent=90,
                reserve_memory_gb=min(32, round(ram * .1, 1)),
                job_memory_gb=max(.5, min(32, round(ram * .2, 1))),
                cores_per_job=min(4, max(1, int(sample["physical_cores"] * .9))))


def _validate(changes):
    if not isinstance(changes, dict):
        raise ValueError("资源策略必须是对象")
    for key, val in changes.items():
        if key in ("enabled", "paused"):
            if not isinstance(val, bool):
                raise ValueError(f"{key} 必须是布尔值")
        elif key in _RANGES:
            low, high, kind = _RANGES[key]
            if (type(val) not in ((int, float) if kind is float else (int,))
                    or not low <= val <= high):
                raise ValueError(f"{key} 超出有效范围 {low}–{high}")
        else:
            raise ValueError(f"未知资源设置 {key}")


def _birth(pid):
    if not pid:
        return None
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, PermissionError):
        return -1


def _alive(pid, birth):
    now = _birth(pid)
    return now is not None and (now == -1 or birth in (-1, None) or abs(now - birth) < .01)


def _prune(jobs):
    for key, job in list(jobs.items()):
        owner = _alive(job["owner"], job["birth"])
        if job["state"] == "waiting":
            if not owner or time.time() - job["updated"] > 45:
                del jobs[key]
        elif not owner or job["state"] == "uncertain":
            # A lost RPC or dead daemon need not imply that HFSS stopped.
            if ((not job["pid"] and not job["port"]) or
                    (job["pid"] and not _alive(job["pid"], job["target_birth"]))):
                del jobs[key]
            else:
                job["state"] = "uncertain"


def retire_claim(data, token):
    if data.get("claim", {}).get("id") != token:
        return
    del data["claim"]
    for key, job in list(data["jobs"].items()):
        if job.get("dispatching") == token:
            del job["dispatching"]
            if job.pop("retiring", None) == "idle":
                del data["jobs"][key]


@contextmanager
def _transaction(root):
    # No worker calls, CPU sampling or sleep while holding the process lock.
    with file_lock(root / "scheduler.lock"):
        path = root / "scheduler.json"
        old = path.read_bytes() if path.exists() else None
        data = json.loads(old) if old is not None else {"version": 1, "policy": {}, "jobs": {}}
        if data.get("version") != 1 or not isinstance(data.get("jobs"), dict):
            raise RuntimeError("资源调度状态不可识别，请检查配置")
        _validate(data["policy"])
        _prune(data["jobs"])
        if "claim" in data and time.time() - data["claim"]["at"] > 30:
            retire_claim(data, data["claim"]["id"])
            event(data, "expired", "停算请求超过有效期，请核实任务状态")
        yield data
        encoded = json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        if old != encoded:
            with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
                tmp = Path(f.name)
                try:
                    f.write(encoded)
                    f.flush()
                    os.fsync(f.fileno())
                except BaseException:
                    f.close()
                    tmp.unlink(missing_ok=True)
                    raise
            try:
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)


def _target(pid, port):
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise ValueError("invalid target pid")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("invalid target port")
    if pid or port:
        match = managed.managed_record(pid=pid, port=None if pid else port)
        if match:
            pid, port = match["pid"], match.get("port") or port
    return dict(pid=pid, port=port, target_birth=_birth(pid))


def _conflict(job, other):
    return any(job.get(k) and job[k] == other.get(k) for k in ("pid", "port", "key"))


def _headroom(sample, policy, active, pressure, hold):
    """Measure each running process once per transaction, independent of queue length."""
    maximum = policy["max_parallel"] if policy["enabled"] else 1
    physical = sample["physical_cores"]
    budget = max(1, physical * policy["cpu_limit_percent"] // 100)
    used = sum(j["cores"] for j in active)
    reserved = sum(j["memory_gb"] for j in active)
    cpu_margin = policy["cpu_limit_percent"] - sample["cpu_percent"]
    # Check reservations and the live measurement separately. Measured usage
    # includes admitted jobs; subtracting their full cost again counts it twice.
    starting = sum(j["cores"] for j in active if time.time() - j["since"] < 5)
    whole_cores = math.floor(physical * cpu_margin / 100)
    if physical * policy["cpu_limit_percent"] < 100 and cpu_margin > 0:
        whole_cores = 1  # Even a single-core machine must be able to start a job.
    free_cpu = min(budget - used, whole_cores - starting)
    # Newly admitted jobs can still be starting and have no observable RSS.
    # Reserve their full growth, discounting only the observed RSS increase of the target desktop.
    growth = sum(max(0, j["memory_gb"] - max(0, _rss(j["pid"]) - j.get("base_rss", 0)))
                 for j in active)
    # The forecast can include growth by existing jobs. Charge the larger
    # of pending growth and measured depletion rather than adding them twice.
    free_ram = min(sample["total_memory_gb"] - reserved,
                   pressure["effective_available_gb"] - growth,
                   pressure["projected_available_gb"]) - pressure["reserve_gb"]
    gate = pressure["reason"] if pressure["blocked"] else ""
    if hold and not gate:
        gate = "AI 临时暂停派单：" + hold["reason"]
    cautious = pressure["level"] == "watch"
    slots = maximum - len(active)
    return min(slots, 1) if cautious else slots, free_cpu, free_ram, gate, cautious


def _capacity(policy, room, *, cores=None, memory=None, core_cap=None):
    free_slots, free_cpu, free_ram, gate, cautious = room
    wanted = cores or policy["cores_per_job"]
    if core_cap and not cores:
        wanted = min(wanted, core_cap)
    memory = max(memory or 0, policy["job_memory_gb"])
    grant = min(wanted, max(1, free_cpu)) if policy["enabled"] and not cores else wanted
    if cautious and policy["enabled"] and not cores:
        grant = min(grant, max(1, policy["cores_per_job"] // 2))
    if policy["paused"]:
        return 0, grant, "已暂停接收新任务"
    if gate:
        return 0, grant, gate
    if free_slots <= 0:
        return 0, grant, "并发名额已满" if policy["enabled"] else "串行模式，等待当前任务结束"
    if free_ram < memory:
        return 0, grant, f"可用内存不足，需 {memory:g} GiB，余 {max(0, free_ram):.1f} GiB"
    if free_cpu < grant:
        return 0, grant, f"CPU 余量不足，需 {grant} 核，余 {max(0, free_cpu)} 核"
    limit = min(free_slots, free_cpu // grant, int(free_ram // memory))
    return limit, grant, f"当前可再接收 {limit} 个默认任务"


def _admission(job, policy, room, active, earlier_ready):
    # A waiting job can receive fewer cores than its original display estimate.
    # Read old ledgers conservatively as fixed-size requests.
    cores = job.get("requested_cores", job["cores"])
    # Evaluate this under the same lock as the live policy, including for
    # queue previews and eligibility checks if concurrency changes mid-wait.
    if cores is None and not policy["enabled"] and job.get("single_core_when_disabled"):
        cores = 1
    count, grant, reason = _capacity(
        policy, room, cores=cores,
        memory=job.get("requested_memory_gb", job["memory_gb"]), core_cap=job.get("core_cap"),
    )
    if count and any(_conflict(job, other) for other in active):
        return False, grant, "同一会话或输出目录正在使用中"
    if count and earlier_ready:
        return False, grant, "等待先到的任务"
    return bool(count), grant, reason


def _snapshot(data, sample):
    from .intervention import candidate

    policy = {**_defaults(sample), **data["policy"]}
    active = [j for j in data["jobs"].values() if j["state"] != "waiting"]
    pressure = observe(data, sample, policy)
    hold = current_hold(data)
    room = _headroom(sample, policy, active, pressure, hold)
    slots, _, reason = _capacity(policy, room)
    earlier_ready = False
    rows = []
    for ident, j in data["jobs"].items():
        row = {k: j[k] for k in ("pid", "label", "cores", "memory_gb", "state")}
        if j.get("stop_unavailable"):
            row["stop_unavailable"] = j["stop_unavailable"]
        if j["state"] == "waiting":
            fits, grant, why = _admission(j, policy, room, active, earlier_ready)
            earlier_ready |= fits
            row["wait_reason"] = "等待派发" if fits else why
            row["cores"] = grant
            row["memory_gb"] = max(j.get("requested_memory_gb", j["memory_gb"]) or 0, policy["job_memory_gb"])
        rows.append(dict(row, id=ident, elapsed_s=max(0, time.time() - j["since"])))
    if any(j["state"] == "uncertain" for j in active):
        reason += "  ·  待核实任务仍保留预算"
    selected = candidate(data, pressure)
    stop_reason = None
    if pressure["level"] == "critical" and not selected:
        if data["pressure"].get("stopped") or data.get("claim"):
            stop_reason = "本次内存告警已有停算请求，请核实实际进度"
        else:
            stop_reason = "无法确认可单独停止的本人专用求解，已限制新任务"
    return dict(sample, policy=policy, available_slots=slots, reason=reason,
                memory_pressure=pressure, ai_hold=hold, events=data.get("events", []), stop_reason=stop_reason,
                eligible_stop=(dict(ticket=selected["solve_ticket"], label=selected["label"])
                               if selected else None),
                reserved_cores=sum(j["cores"] for j in active),
                reserved_memory_gb=sum(j["memory_gb"] for j in active),
                running=len(active), waiting=len(rows) - len(active), jobs=rows)


def resource_status():
    sample = _sample()
    with _transaction(resource_directory()) as data:
        return _snapshot(data, sample)


def was_interrupted(ticket, ledger_id=None):
    with _transaction(resource_directory()) as data:
        if ledger_id is not None and ledger_id != data.get("ledger_id"):
            raise RuntimeError("调度记录与提交时不符，无法核对停算状态")
        return ticket in data.get("interrupted", {})


def clear_ai_hold(hold_id: str):
    """Operator-only. Never unpause the operator gate or reset pressure."""
    sample = _sample()
    with _transaction(resource_directory()) as data:
        hold = current_hold(data)
        if hold and hold["id"] != hold_id:
            raise ValueError("暂停指令已更新，请刷新后重试")
        if hold:
            del data["ai_hold"]
            event(data, "cleared", "操作员已解除 AI 临时暂停")
        return _snapshot(data, sample)


def update_policy(changes: dict):
    """Operator-only entry point used by the desktop application."""
    _validate(changes)
    sample = _sample()
    with _transaction(resource_directory()) as data:
        policy = {**_defaults(sample), **data["policy"], **changes}
        if policy["reserve_memory_gb"] + policy["job_memory_gb"] > sample["total_memory_gb"]:
            raise ValueError("预留内存和单任务估算之和不能超过本机物理内存")
        if policy["cores_per_job"] > sample["physical_cores"]:
            raise ValueError("单任务核数不能超过物理核数")
        budget = max(1, sample["physical_cores"] * policy["cpu_limit_percent"] // 100)
        if not policy["enabled"] and policy["cores_per_job"] > budget:
            raise ValueError("串行模式下默认核数不能超过 CPU 阈值对应的核数")
        data["policy"] = policy
        return _snapshot(data, sample)


def _rss(pid):
    if pid:
        try:
            return psutil.Process(pid).memory_info().rss / _GIB
        except (psutil.Error, OSError):
            pass
    return 0.0


class Lease:
    """A unique ticket, updated under a cross-process transaction."""

    def __init__(self, label, *, pid=None, port=None, cores=None, memory_gb=None,
                 key=None, timeout_s=300, core_cap=None, single_core_when_disabled=False):
        if cores is not None and (type(cores) is not int or cores < 1):
            raise ValueError("cores must be a positive integer")
        if core_cap is not None and (type(core_cap) is not int or core_cap < 1):
            raise ValueError("core_cap must be a positive integer")
        if cores and core_cap and cores > core_cap:
            raise ValueError("explicit core count exceeds core_cap")
        if memory_gb is not None:
            _validate({"job_memory_gb": memory_gb})
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("invalid resource wait")
        self.id = uuid4().hex
        self.closed = threading.Event()
        self.root = resource_directory()
        self.deadline = time.monotonic() + timeout_s
        self.cores = self.request = cores
        self.core_cap = core_cap
        self.memory_gb = memory_gb
        self.enabled = False
        self.target = _target(pid, port)
        self.base = dict(label=str(label)[:120], key=key, **self.target,
                         owner=os.getpid(), birth=_birth(os.getpid()))
        if single_core_when_disabled:
            self.base["single_core_when_disabled"] = True

    def _try(self):
        sample = _sample()
        now = time.time()
        with _transaction(self.root) as data:
            policy = {**_defaults(sample), **data["policy"]}
            jobs = data["jobs"]
            active = [j for j in jobs.values() if j["state"] != "waiting"]
            job = jobs.setdefault(self.id, dict(self.base, state="waiting", since=now))
            memory = max(self.memory_gb or 0, policy["job_memory_gb"])
            job.update(cores=self.request or policy["cores_per_job"], memory_gb=memory,
                       requested_cores=self.request, requested_memory_gb=self.memory_gb, core_cap=self.core_cap)
            if now - job.get("updated", 0) >= 10:
                job["updated"] = now
            pressure = observe(data, sample, policy)
            room = _headroom(sample, policy, active, pressure, current_hold(data))
            count, grant, reason = _admission(job, policy, room, active, False)
            if count:
                # Eligible FIFO: compare flexible and fixed requests by the same rules.
                for ident, earlier in jobs.items():
                    if ident == self.id:
                        break
                    if earlier["state"] == "waiting" and _admission(earlier, policy, room, active, False)[0]:
                        count, reason = False, "等待先到的任务"
                        break
            if count:
                self.enabled = policy["enabled"]
                self.ledger_id = data.setdefault("ledger_id", uuid4().hex)
                self.cores = grant
                self.memory_gb = memory
                job.update(state="running", since=now, cores=grant, base_rss=_rss(job["pid"]))
                return True
        # Commit pressure and recovery state even when a zero-wait job is refused.
        if time.monotonic() >= self.deadline:
            raise ResourceBusy(f"RESOURCE_BUSY: {reason}")
        return False

    def _watch(self):
        # Keep sampling even when the UI is closed and native Analyze blocks.
        while not self.closed.wait(2):
            try:
                sample = _sample()
                if self.closed.is_set():
                    return
                with _transaction(self.root) as data:
                    if self.id not in data["jobs"]:
                        return
                    observe(data, sample, {**_defaults(sample), **data["policy"]})
                    current_hold(data)
            except (OSError, RuntimeError, ValueError, psutil.Error):
                continue  # Admission still requires a fresh successful sample.

    def monitor(self):
        threading.Thread(target=self._watch, name="aedt-memory", daemon=True).start()
        return self

    def begin_solve(self, project_name=None, design_name=None, setup_name=None):
        """Close the preflight gap. Rotate the stop capability on every setup."""
        from .intervention import dedicated

        sample = _sample()
        with _transaction(self.root) as data:
            job = data["jobs"][self.id]
            policy = {**_defaults(sample), **data["policy"]}
            pressure = observe(data, sample, policy)
            hold = current_hold(data)
            if job.get("stop_sent"):
                raise MemoryStop("MEMORY_PROTECTION_STOP: 已请求停止，禁止继续提交")
            if pressure["blocked"] or hold or policy["paused"]:
                reason = pressure["reason"] if pressure["blocked"] else "已暂停派单"
            else:
                if (all(isinstance(s, str) and s.strip() for s in (project_name, design_name, setup_name))
                        and dedicated(job)):
                    job.pop("armed_at", None)
                    job.update(solve_ticket=uuid4().hex, solve_since=time.time(),
                               project_name=project_name, design_name=design_name, setup_name=setup_name)
                    return job["solve_ticket"]
                return
        raise ResourceBusy(f"RESOURCE_BUSY: {reason}")

    def finish_solve(self):
        """Fence the previous setup before post-processing or another submit."""
        with _transaction(self.root) as data:
            job = data["jobs"][self.id]
            job.pop("solve_ticket", None)
            if job.get("stop_sent"):
                event(data, "interrupted", "本轮已发出停算请求，结果不参与验收")
                return True
        return False

    def bind(self, pid: int, port: int | None = None):
        """Bind a pre-launch reservation to the resulting private desktop."""
        target = _target(pid, port)
        with _transaction(self.root) as data:
            jobs = data["jobs"]
            if self.id not in jobs or any(
                i != self.id and j["state"] != "waiting" and _conflict(target, j)
                for i, j in jobs.items()
            ):
                raise ResourceBusy("RESOURCE_BUSY: 目标会话已被占用")
            self.target = target
            jobs[self.id].update(**target, base_rss=_rss(pid))

    def release(self, *, uncertain=False):
        self.closed.set()
        with _transaction(self.root) as data:
            jobs = data["jobs"]
            if self.id not in jobs:
                return
            if jobs[self.id].get("dispatching"):
                jobs[self.id]["retiring"] = "uncertain" if uncertain else "idle"
                jobs[self.id]["state"] = "uncertain"
            elif uncertain and jobs[self.id]["state"] != "waiting":
                jobs[self.id]["state"] = "uncertain"
            else:
                del jobs[self.id]

    def acquire(self):
        try:
            while not self._try():
                time.sleep(min(1.5, max(.01, self.deadline - time.monotonic())))
            return self.monitor()
        except BaseException:
            self.release()
            raise


async def acquire_async(label, **kwargs):
    ticket = Lease(label, **kwargs)
    try:
        while True:
            # _try writes a ticket: cancellation must never race a late write.
            pending = asyncio.create_task(asyncio.to_thread(ticket._try))
            try:
                if await asyncio.shield(pending):
                    return ticket.monitor()
            except asyncio.CancelledError:
                await pending
                raise
            await asyncio.sleep(min(1.5, max(.01, ticket.deadline - time.monotonic())))
    except BaseException:
        await asyncio.to_thread(ticket.release)
        raise
