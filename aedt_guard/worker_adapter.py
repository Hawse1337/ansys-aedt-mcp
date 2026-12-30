"""Worker-backed adapter used by guarded runs (MCP tools and the daemon).

All AEDT access goes through the existing PyAEDT broker (``worker_client``), so
the adapter inherits the same attach hardening and run-token enforcement.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any


def _target(pid: int | None, port: int | None) -> Any:
    from aedt_target import AedtTarget

    return AedtTarget.from_values(pid=pid, port=port)


def _default_client() -> Any:
    from worker_client import WorkerClient

    return WorkerClient()


class GuardedAdapter:
    """Bridge the runner to the PyAEDT worker over the existing broker."""

    def __init__(
        self,
        *,
        pid: int | None,
        port: int | None,
        project_name: str,
        design_name: str,
        setup_name: str,
        cuts: list[str],
        worker_timeout: float,
        sweep_name: str | None = None,
        farfield_setup: str | None = None,
        extra_setups: list[str] | None = None,
        run_token: str | None = None,
        solver_settings: dict[str, Any] | None = None,
        client: Any = None,
    ):
        self.pid = pid
        self.port = port
        self.project_name = project_name
        self.design_name = design_name
        self.setup_name = setup_name
        self.cuts = cuts
        self.worker_timeout = worker_timeout
        self.sweep_name = sweep_name
        self.farfield_setup = farfield_setup
        self.extra_setups = list(extra_setups or [])
        self.run_token = run_token
        self.solver_settings = solver_settings or {}
        self.client = client
        self.solve_in_flight = False
        self.allocated = False
        self.lease = None

    def reserve_resources(self, spec, run_id, timeout_s):
        """Admit before preflight, for both daemon and in-process execution."""
        from .resources import Lease

        policy = spec.get("execution_policy", {})
        requested = self.solver_settings.get("total_cores")
        serial_auto = requested is None and self.solver_settings.get("frequency_distribution") == "serial"
        ticket = Lease(
            f"{self.design_name} · {self.setup_name} · {run_id}",
            pid=self.pid, port=self.port, key="guarded:" + run_id,
            cores=requested, single_core_when_disabled=serial_auto,
            core_cap=policy.get("max_total_cores"),
            memory_gb=policy.get("estimated_memory_gb"),
            timeout_s=min(300, max(0, timeout_s)),
        ).acquire()
        self.lease = ticket
        self.allocated = ticket.enabled
        if requested is None and (ticket.enabled or serial_auto):
            effective = {**self.solver_settings.get("effective", {}), "num_cores": ticket.cores, "num_tasks": 1}
            self.solver_settings = {**self.solver_settings, "total_cores": ticket.cores,
                                    "effective": effective}
        return ticket

    def _call(self, command: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from aedt_guard.audit import append_state_audit

        target = _target(self.pid, self.port)
        base = {
            "command": command,
            "pid": self.pid,
            "port": self.port,
            "source": "guarded_adapter",
            "at_utc": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
        }
        try:
            result = (self.client or _default_client()).execute(
                target, command, arguments, timeout=self.worker_timeout
            )
        except Exception as exc:  # noqa: BLE001 - audited then re-raised
            # This verdict is emitted by the guard before calling Analyze.
            # Transport errors and unknown failures must retain the reservation.
            from worker_client import WorkerRemoteError
            if (command == "analyze_design" and isinstance(exc, WorkerRemoteError)
                    and exc.message.startswith("E_UNGUARDED_ANALYZE:")):
                self.solve_in_flight = False
            append_state_audit({**base, "allowed": False,
                                "detail": "%s: %s" % (type(exc).__name__, exc)})
            if (command == "analyze_design" and isinstance(exc, WorkerRemoteError)
                    and exc.message.startswith("RESOURCE_BUSY:")):
                from .resources import ResourceBusy

                self.solve_in_flight = False
                raise ResourceBusy(exc.message) from exc
            raise
        if not isinstance(result, dict):
            append_state_audit({**base, "allowed": False, "detail": "non-object result"})
            raise TypeError(f"AEDT worker command {command} returned a non-object result")
        append_state_audit({**base, "allowed": True})
        return result

    def preflight(self) -> dict[str, Any]:
        return self._call(
            "preflight_design",
            {
                "project_name": self.project_name,
                "design_name": self.design_name,
                "setup_name": self.setup_name,
            },
        )

    def submit(self) -> dict[str, Any]:
        return self.analyze_setup(self.setup_name)

    def _solver_idle(self):
        from .resources import MemoryStop

        self.solve_in_flight = False
        if self.lease and self.lease.finish_solve():
            raise MemoryStop("MEMORY_PROTECTION_STOP: 已请求安全停算，本轮结果不参与验收")

    def wait(self, timeout_s: float, poll_interval_s: float) -> dict[str, Any]:
        started = time.monotonic()
        polls = 0
        saw_running = False
        settle_s = min(float(timeout_s), max(2.0, 4.0 * float(poll_interval_s)))
        while True:
            status = self._call(
                "analysis_status",
                {
                    "project_name": self.project_name,
                    "design_name": self.design_name,
                    "setup_name": self.setup_name,
                },
            )
            polls += 1
            running = status.get("running")
            if type(running) is not bool:
                raise RuntimeError("missing or invalid solver activity")
            if running:
                saw_running = True
            if not running:
                # AEDT can report idle for a few seconds before the solver shows
                # up; do not treat that as completion until either the solver was
                # observed running, or the settle window has elapsed.
                if saw_running or (time.monotonic() - started) >= settle_s:
                    self._solver_idle()
                    return {"running": False, "poll_count": polls, "last": status,
                            "saw_running": saw_running}
            if time.monotonic() - started >= timeout_s:
                return {"running": True, "timed_out": True, "poll_count": polls,
                        "saw_running": saw_running}
            time.sleep(poll_interval_s)

    def finalize(self) -> dict[str, Any]:
        # Probe only setups this run was told to solve: a reused project may
        # contain other setups/sweeps that belong to different experiments, and
        # their absence of solution data must not fail this run.
        arguments: dict[str, Any] = {
            "project_name": self.project_name,
            "design_name": self.design_name,
        }
        setups = [name for name in [self.setup_name, *self.extra_setups] if name]
        if setups:
            arguments["setups"] = list(dict.fromkeys(setups))
        return self._call("finalize_solve", arguments)

    def export_touchstone(self, path: Path) -> dict[str, Any]:
        return self._call(
            "export_results",
            {
                "output_path": str(path),
                "export_type": "touchstone",
                "setup_name": self.setup_name,
                **({"sweep_name": self.sweep_name} if self.sweep_name else {}),
            },
        )

    def export_farfield(self, output_dir: Path, cuts: list[str],
                        frequencies: list[float] | None = None,
                        include_directivity: bool = False, realized_gain_run_id: str | None = None,
                        realized_gain_sphere: str | None = None) -> dict[str, Any]:
        arguments = {
            "project_name": self.project_name,
            "design_name": self.design_name,
            # far fields often live on a dedicated setup (e.g. FF_Swp), not on
            # the S11 setup that produced the touchstone.
            "setup_name": self.farfield_setup or self.setup_name,
            "output_dir": str(output_dir),
            "cuts": cuts,
        }
        # The touchstone sweep belongs to the S11 setup. When far fields come
        # from a different setup (e.g. FF_Swp) that sweep does not exist there
        # and create_report fails, so only inherit it for the same setup.
        if self.sweep_name and not self.farfield_setup:
            arguments["sweep_name"] = self.sweep_name
        if frequencies:
            arguments["frequencies_ghz"] = list(frequencies)
        if include_directivity:
            arguments["include_directivity"] = True
        if realized_gain_run_id is not None:
            arguments["realized_gain_run_id"] = realized_gain_run_id
            if realized_gain_sphere is not None:
                arguments["realized_gain_sphere"] = realized_gain_sphere
        return self._call("export_farfield_report", arguments)

    def analyze_setup(self, setup_name: str) -> dict[str, Any]:
        """Submit one of this run's setups with the resolved solver policy."""
        distribution = self.solver_settings.get("frequency_distribution")
        if distribution not in (None, "serial"):
            raise ValueError("unsupported frequency_distribution in guarded solver settings")
        ticket = (self.lease.begin_solve(self.project_name, self.design_name, setup_name)
                  if self.lease else None)
        self.solve_in_flight = True
        result = self._call(
            "analyze_design",
            {
                **({"use_auto_settings": False} if self.allocated else {}),
                **({"_resource_ticket": ticket} if ticket else {}),
                "project_name": self.project_name,
                "design_name": self.design_name,
                "setup_name": setup_name,
                "save_before_solve": False,
                **({"run_token": self.run_token} if self.run_token else {}),
                **({"frequency_distribution": distribution} if distribution is not None else {}),
                **({
                    key: value
                    for key, value in (self.solver_settings.get("effective") or {}).items()
                    if value not in (None, 0)
                }),
            },
        )

        if result.get("native_blocking") is True or result.get("started") is False:
            self._solver_idle()
        return result

    def wait_setup(self, setup_name: str, timeout_s: float,
                   poll_interval_s: float) -> dict[str, Any]:
        started = time.monotonic()
        polls = 0
        saw_running = False
        settle_s = min(float(timeout_s), max(2.0, 4.0 * float(poll_interval_s)))
        while True:
            status = self._call(
                "analysis_status",
                {"project_name": self.project_name, "design_name": self.design_name,
                 "setup_name": setup_name},
            )
            polls += 1
            running = status.get("running")
            if type(running) is not bool:
                raise RuntimeError("missing or invalid solver activity")
            if running:
                saw_running = True
            if not running and (saw_running or (time.monotonic() - started) >= settle_s):
                self._solver_idle()
                return {"running": False, "poll_count": polls, "last": status,
                        "saw_running": saw_running}
            if time.monotonic() - started >= timeout_s:
                return {"running": True, "timed_out": True, "poll_count": polls,
                        "saw_running": saw_running}
            time.sleep(poll_interval_s)

    def reset_connection(self) -> dict[str, Any]:
        """Drop the cached PyAEDT handle so the next call reattaches cleanly."""
        return self._call("disconnect_from_aedt", {})

    def abort(self) -> dict[str, Any]:
        return self._call("abort_analysis", {"project_name": self.project_name,
                                             "design_name": self.design_name})

    def export_convergence(self, path: Path) -> dict[str, Any]:
        return self._call(
            "export_results",
            {
                "output_path": str(path),
                "export_type": "convergence",
                "setup_name": self.setup_name,
            },
        )







