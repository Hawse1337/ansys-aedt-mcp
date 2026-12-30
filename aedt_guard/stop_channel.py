"""One-shot clean stop in an isolated helper, independent of a busy solve broker."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
import math
import os
import re

import psutil

import pyaedt_backend as backend
from . import adoption, existing_desktop


def _same_target(pid: int, birth: float, port: int) -> bool:
    """The registry alone cannot establish that a live process is headless."""
    if backend._existing_target_owner({"new_desktop": False, "aedt_process_id": pid}) != (pid, birth):
        return False
    if backend._pid_launch_hints(pid) != (port, True) or port not in adoption.listeners(pid):
        return False
    owner = psutil.Process(pid).username().casefold()
    if not owner or owner != psutil.Process().username().casefold():
        return False
    return os.name != "nt" or adoption._session(pid) == adoption._session(os.getpid())


def _refused(message: str) -> dict:
    return {"status": "refused", "message": message}


def request_clean_stop(job: Mapping, authorize: Callable[[], bool]) -> dict:
    """Only the caller's final authorization can vouch for the active job and memory pressure.

    StopSimulations acts on the entire desktop. Never select a project/design or
    construct an application object here. Finding a setup only confirms its
    existence. The caller must also prove exclusive ownership of the submission.
    """
    desktop = None
    try:
        pid, birth, port = job["pid"], job["target_birth"], job["port"]
        version = job["version"]
        project, design, setup = job["project_name"], job["design_name"], job["setup_name"]
        if (type(pid) is not int or pid <= 0 or type(port) is not int or not 0 < port <= 65535
                or type(birth) not in (int, float) or not math.isfinite(birth) or birth <= 0
                or not isinstance(version, str) or not re.fullmatch(r"\d{4}\.\d+", version)
                or not all(isinstance(s, str) and s.strip() for s in (project, design, setup))):
            return _refused("任务缺少明确的 AEDT 实例、工程、设计或求解设置。")
        if not _same_target(pid, birth, port):
            return _refused("无法核实专用无界面 AEDT 实例的进程、账户或端口。")

        native = existing_desktop.find_running_desktop(pid, version)
        if native is None:
            desktop = backend._default_desktop_factory(
                version=version, non_graphical=True, new_desktop=False, close_on_exit=False,
                machine="localhost", port=port, _adopt_owner=(pid, birth),
            )
            native = desktop.odesktop
        existing_desktop._check_native(native, pid, version)
        if existing_desktop.native_grpc_port(native) not in (None, port):
            return _refused("AEDT 原生端口与任务不符。")
        active, selected = existing_desktop._active_selection(native, project, design)
        if existing_desktop._names(native.GetProjectList()) != [active.GetName()]:
            return _refused("无法确认目标工程是该实例唯一打开的工程。")
        setups = existing_desktop._names(selected.GetModule("AnalysisSetup").GetSetups())
        if setups.count(setup) != 1:
            return _refused("活动设计中无法唯一确认目标求解设置。")
        if not _same_target(pid, birth, port):
            return _refused("核验期间 AEDT 实例身份发生变化。")

        # Probe the native API even on 2023 R1 where the PyAEDT property is
        # unavailable. A blocked Analyze call is not evidence of a live solve.
        try:
            running = native.AreThereSimulationsRunning()
        except Exception:
            return _refused("当前 AEDT 无法查询原生求解状态，未发送停止请求。")
        if type(running) not in (int, float, bool) or running != 1:
            return _refused("无法确认该实例只有一个正在运行的求解。")
        stop = getattr(native, "StopSimulations", None)
        if not callable(stop):
            return _refused("当前 AEDT 不支持原生安全停止。")
        if authorize() is not True:
            return _refused("停止条件或授权已变化，未发送停止请求。")
        try:
            reply = stop(True)
            # Native return types vary. Treat void, unrecognised text and
            # transport failures as indeterminate, never as proof of exit.
            if ((type(reply) in (int, float, bool) and reply == 1)
                    or (isinstance(reply, str) and reply.strip().casefold() in {
                        "ok", "true", "success", "accepted", "stop requested", "stopping",
                    })):
                return {"status": "requested", "message": "已向 AEDT 请求安全停止，尚未确认求解退出。"}
        except Exception:
            return {"status": "unknown", "message": "停止请求的返回状态未知，请核实当前求解状态。"}
        return {"status": "unknown", "message": "AEDT 未确认接受停止请求，请核实当前求解状态。"}
    except Exception:
        return _refused("无法核实 AEDT 实例、活动任务或最终授权，未发送停止请求。")
    finally:
        if desktop is not None:
            # Only release this client's handles. A release failure cannot undo
            # an already dispatched request or justify a second one.
            with suppress(Exception):
                desktop.release_desktop(close_projects=False, close_on_exit=False)
