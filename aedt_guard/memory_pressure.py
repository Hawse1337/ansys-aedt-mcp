"""Shared memory trend and recovery gates. No desktop or worker calls."""
from __future__ import annotations

import ctypes
import math
import os
import time


class _PerformanceInfo(ctypes.Structure):
    _fields_ = ([("cb", ctypes.c_uint32)] +
                [(key, ctypes.c_size_t) for key in (
                    "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal",
                    "PhysicalAvailable", "SystemCache", "KernelTotal", "KernelPaged",
                    "KernelNonpaged", "PageSize")] +
                [(key, ctypes.c_uint32) for key in ("HandleCount", "ProcessCount", "ThreadCount")])


def commit_headroom():
    """Remaining system commit, including the effects of all other applications."""
    if os.name != "nt":
        return None
    info = _PerformanceInfo()
    info.cb = ctypes.sizeof(info)
    try:
        if (ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(info), info.cb)
                and info.PageSize and info.CommitLimit):
            return max(0, info.CommitLimit - info.CommitTotal) * info.PageSize / (1024 ** 3)
    except (AttributeError, OSError):
        pass
    return None


def event(data, action, message):
    data["events"] = (data.get("events", []) + [
        dict(at=time.time(), action=action, message=message[:240])
    ])[-24:]


def current_hold(data):
    entry = data.get("ai_hold")
    if entry:
        remaining = entry["until"] - time.time()
        if remaining > 0:
            return dict(entry, remaining_s=math.ceil(remaining))
        del data["ai_hold"]
        event(data, "expired", "AI 临时暂停已到期，继续按资源策略调度")
    return None


def observe(data, sample, policy):
    """One trend shared by all schedulers. A forecast alone can never permit a stop."""
    now = time.time()
    total = sample["total_memory_gb"]
    commit = sample.get("commit_available_gb")
    available = sample["available_memory_gb"]
    free = min(available, commit) if commit is not None else available
    if not math.isfinite(free) or not 0 <= free <= total or total <= 0:
        raise RuntimeError("内存采样异常，暂停新任务")
    # A generous operator reserve must never raise the emergency stop threshold.
    danger = min(16, total * .04)
    reserve = max(policy["reserve_memory_gb"], min(24, total * .06))
    margin = min(4, total * .02, policy["job_memory_gb"] / 2)
    state = data.setdefault("pressure", {})
    points = state.setdefault("points", [])
    if points and not 0 <= now - points[-1][0] <= 30:
        points.clear()
        state.pop("stable_since", None)
    # Coalesce concurrent callers. Do not extrapolate a few milliseconds of noise.
    if not points or now - points[-1][0] >= 1:
        points.append([now, free])
        del points[:-8]
    slopes = [(value - free) / (now - at) for at, value in points if 1 <= now - at <= 6]
    drop = max(0., sum(slopes) / len(slopes)) if slopes else 0.
    projected = max(0., free - 5 * drop)
    previous = state.get("level", "normal")
    remaining = 0.
    blocked = True
    if free <= danger:
        level, reason = "critical", f"内存危急，实际余量 {free:.1f} GiB，已暂停派单"
    elif projected <= reserve:
        level, reason = "watch", f"内存不足，预计 5 秒后余 {projected:.1f} GiB，已暂停派单"
    elif state.get("blocked"):
        level = "recovering"
        if projected < reserve + margin:
            state.pop("stable_since", None)
        since = state.setdefault("stable_since", now) if projected >= reserve + margin else now
        remaining = max(0., 15 - (now - since))
        blocked = remaining > 0
        reason = f"等待内存稳定，至少还需 {math.ceil(remaining)} 秒"
    else:
        blocked = False
    if not blocked:
        state.pop("stopped", None)
        if projected < reserve + 2 * policy["job_memory_gb"]:
            level, reason = "watch", "内存余量偏低，限制新任务并发和自动核数"
        else:
            level, reason = "normal", "内存余量正常"
    if level != "recovering":
        state.pop("stable_since", None)
    if previous != level or blocked != state.get("blocked", False):
        event(data, level, reason)
    state.update(level=level, blocked=blocked)
    return dict(level=level, reason=reason, blocked=blocked, drop_gb_s=drop,
                effective_available_gb=free, projected_available_gb=projected,
                reserve_gb=reserve, critical_gb=danger, commit_available_gb=commit,
                stable_seconds_remaining=remaining)
