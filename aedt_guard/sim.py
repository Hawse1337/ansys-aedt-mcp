"""Guarded simulation state machine and orchestration.

The runner owns the run lifecycle and is the only place that may advance a run
to ``COMPLETED``. Metrics become visible only after ``VALIDATING`` finished, so
an agent can never read numbers from an unfinished or unsaved solve.

Stages: CREATED -> PREPARED -> SOLVING -> SOLVED -> EXPORTING -> VALIDATING
        -> COMPLETED (feasible or infeasible, both are valid completions)
Failures: FAILED (hard error, nothing to recover) or RECOVERY_REQUIRED (the
solver may still be running or the project was not saved; re-enter and recover).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from worker_client import WorkerPendingError, WorkerTimeoutError

STAGES = (
    "CREATED",
    "PREPARED",
    "SOLVING",
    "SOLVED",
    "EXPORTING",
    "VALIDATING",
    "COMPLETED",
)
FAILED = "FAILED"
RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
TERMINAL = {FAILED, RECOVERY_REQUIRED, "COMPLETED"}


class GuardError(RuntimeError):
    """Raised when the guarded workflow cannot continue."""


class Adapter(Protocol):
    """Everything the runner needs from the outside world (MCP/PyAEDT)."""

    def preflight(self) -> dict[str, Any]: ...

    def submit(self) -> dict[str, Any]: ...

    def wait(self, timeout_s: float, poll_interval_s: float) -> dict[str, Any]: ...

    def finalize(self) -> dict[str, Any]: ...

    def export_touchstone(self, path: Path) -> dict[str, Any]: ...

    def export_farfield(self, output_dir: Path, cuts: list[str],
                        frequencies: list[float] | None = None,
                        include_directivity: bool = False, realized_gain_run_id: str | None = None,
                        realized_gain_sphere: str | None = None) -> dict[str, Any]: ...

    def export_convergence(self, path: Path) -> dict[str, Any]: ...

    def abort(self) -> dict[str, Any]:
        """Best-effort stop of the running solve (budget enforcement)."""


def named_metrics(result: dict[str, Any], spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map evaluator output (keyed by metric kind) onto spec metric ids."""
    metrics = result.get("metrics") or {}
    scoped = result.get("metrics_by_id", {})
    named: dict[str, dict[str, Any]] = {}
    for metric in spec.get("metrics", []):
        kind = metric["kind"]
        payload = scoped.get(metric["id"], metrics.get(kind))
        if not isinstance(payload, dict):
            continue
        entry = dict(payload)
        entry["unit"] = metric.get("unit")
        if kind == "s11" and "value" not in entry:
            entry["value"] = payload.get("worst_db")
        named[metric["id"]] = entry
    return named


def hard_results(result: dict[str, Any], spec: dict[str, Any]) -> dict[str, bool]:
    hard = result.get("hard") or {}
    return {metric["id"]: bool(hard.get(metric["id"], False)) for metric in spec.get("metrics", [])}


def last_stage(stage_log: list[dict[str, Any]] | None) -> str | None:
    """Return the most recent stage name from a persisted stage log."""
    stages = [entry.get("stage") for entry in (stage_log or []) if entry.get("stage")]
    return str(stages[-1]) if stages else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _export_with_retry(export, *args: Any, attempts: int = 2,
                       delay_s: float = 5.0, on_retry: Any = None,
                       **kwargs: Any) -> Any:
    """Export immediately after a solve; AEDT occasionally refuses the first call.

    Report creation / file export can transiently fail when they arrive before
    AEDT has refreshed the solution context (observed as CreateReport /
    ExportToFile gRPC errors right after a solve). One bounded retry removes
    the flakiness without hiding a real export failure.
    """
    last_error: Exception | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            return export(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - retried once, then re-raised
            last_error = exc
            if attempt + 1 < max(1, int(attempts)):
                if on_retry is not None:
                    try:
                        on_retry()
                    except Exception:  # noqa: BLE001 - the retry still runs
                        pass
                time.sleep(delay_s)
    raise last_error  # type: ignore[misc]


class CampaignRunner:
    """Advance one run through the state machine and persist every transition."""

    def __init__(
        self,
        *,
        store: Any,
        adapter: Adapter,
        spec: dict[str, Any],
        run_id: str,
        artifact_dir: str | Path,
        params: dict[str, Any] | None = None,
        cuts: list[str] | None = None,
        timeout_s: float = 3600.0,
        poll_interval_s: float = 5.0,
        frequency_ghz: float | None = None,
        frequencies: list[float] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        on_completed: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.store = store
        self.adapter = adapter
        self.spec = spec
        self.run_id = run_id
        self.artifact_dir = Path(artifact_dir)
        self.params = params or {}
        self.cuts = list(cuts or ["theta_phi0", "phi_theta90"])
        self.timeout_s = float(timeout_s)
        self.poll_interval_s = float(poll_interval_s)
        self.frequency_ghz = frequency_ghz
        self.frequencies = list(frequencies) if frequencies else None
        self.sleep = sleep
        self.evaluator = evaluator
        self.on_completed = on_completed
        self.stage_log: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- helpers
    def _stage(self, stage: str, **detail: Any) -> None:
        self.stage_log.append({"stage": stage, "at": _now(), **detail})
        notes = json.dumps(self.stage_log, ensure_ascii=False)
        self.store.set_status(self.run_id, stage, notes=notes)

    def _abort_and_fail(self, message: str) -> None:
        """Best-effort stop of a running solve, then mark the run failed."""
        abort = getattr(self.adapter, "abort", None)
        detail: dict[str, Any] = {}
        if callable(abort):
            try:
                detail = dict(abort() or {})
            except Exception as exc:  # noqa: BLE001
                detail = {"abort_error": str(exc)[:200]}
        self._fail(FAILED, message, **detail)

    def _fail(self, stage: str, error: Any, **extra: Any) -> None:
        self._stage(stage, error=str(error)[:600], **extra)
        self.store.set_status(self.run_id, stage, notes=json.dumps(self.stage_log, ensure_ascii=False))

    def _record_engine_failure(self, native_errors: list[str]) -> bool:
        if not any("engine terminated unexpectedly" in message.casefold() for message in native_errors):
            return False
        self._fail(
            FAILED, "E_SOLVE_ENGINE_EXIT: AEDT reported an unexpected engine termination",
            native_errors=native_errors,
        )
        return True

    # -------------------------------------------------------------------- run
    def run(self) -> str:
        # Admission waits are outside the solve time budget. Each new setup
        # rechecks memory pressure before it starts.
        acquire = getattr(type(self.adapter), "reserve_resources", None)
        if acquire is None:
            return self._run_admitted()
        try:
            lease = acquire(self.adapter, self.spec, self.run_id, self.timeout_s)
        except Exception as exc:
            from .resources import ResourceBusy
            code = "RESOURCE_BUSY" if isinstance(exc, ResourceBusy) else "RESOURCE_ERROR"
            self._fail(FAILED, f"resource admission failed: {exc}", submitted=False, reason_code=code)
            return FAILED
        try:
            # The queued request stays immutable. Record the settings the
            # adapter will actually submit, including its dynamically chosen cores.
            settings = getattr(self.adapter, "solver_settings", None)
            return self._run_admitted({
                **({"solver_settings": settings} if isinstance(settings, dict) and settings else {}),
                "resource_allocation": {
                    "cores": lease.cores, "memory_gb": lease.memory_gb,
                    "parallel_enabled": lease.enabled, "ticket": lease.id,
                    "ledger_id": getattr(lease, "ledger_id", None),
                }
            })
        finally:
            lease.release(uncertain=self.adapter.solve_in_flight)

    def _run_admitted(self, admission: dict | None = None) -> str:
        from .resources import MemoryStop, ResourceBusy

        policy = self.spec.get("execution_policy") or {}
        budget_s = None
        if policy.get("max_run_minutes"):
            budget_s = float(policy["max_run_minutes"]) * 60.0
        started = time.monotonic()

        def budget_exceeded() -> bool:
            return budget_s is not None and (time.monotonic() - started) >= budget_s

        try:
            pre = self.adapter.preflight()
        except Exception as exc:  # noqa: BLE001
            self._fail(FAILED, f"preflight failed: {exc}")
            return FAILED
        self._stage("PREPARED", **{k: pre.get(k) for k in ("validation_passed", "ff_sphere_present")},
                    **(admission or {}))
        if not pre.get("validation_passed", True):
            self._fail(FAILED, "preflight validation failed")
            return FAILED

        try:
            submitted = self.adapter.submit()
        except ResourceBusy as exc:
            self._fail(FAILED, exc, submitted=False, reason_code="RESOURCE_BUSY")
            return FAILED
        except MemoryStop as exc:
            self._fail(FAILED, exc, submitted=True, reason_code="MEMORY_PROTECTION_STOP")
            return FAILED
        except (WorkerTimeoutError, WorkerPendingError) as exc:
            self._fail(RECOVERY_REQUIRED, f"solve response pending: {exc}")
            return RECOVERY_REQUIRED
        except Exception as exc:  # noqa: BLE001
            self._fail(FAILED, f"submit failed: {exc}")
            return FAILED
        native_blocking = submitted.get("native_blocking") is True
        native_errors = submitted.get("native_errors") or []
        self._stage(
            "SOLVING",
            started=bool(submitted.get("started")),
            **({"native_blocking": True} if native_blocking else {}),
        )
        if self._record_engine_failure(native_errors):
            return FAILED
        if not native_blocking and submitted.get("started") is False:
            self._fail(FAILED, "solver submission was refused")
            return FAILED

        if native_blocking:
            if submitted.get("started") is not True:
                self._fail(
                    FAILED, "native blocking solve returned an error",
                    **({"native_errors": native_errors} if native_errors else {}),
                )
                return FAILED
            waited = {"poll_count": 0}
        else:
            try:
                waited = self.adapter.wait(
                    min(self.timeout_s, budget_s) if budget_s is not None else self.timeout_s,
                    self.poll_interval_s,
                )
            except MemoryStop as exc:
                self._fail(FAILED, exc, submitted=True, reason_code="MEMORY_PROTECTION_STOP")
                return FAILED
            except Exception as exc:  # noqa: BLE001
                self._fail(RECOVERY_REQUIRED, f"wait failed: {exc}")
                return RECOVERY_REQUIRED
        if waited.get("timed_out"):
            if budget_exceeded():
                self._abort_and_fail(
                    f"BUDGET_EXCEEDED: run exceeded max_run_minutes="
                    f"{policy.get('max_run_minutes')} and was stopped"
                )
                return FAILED
            self._fail(
                RECOVERY_REQUIRED,
                f"solver still running after {self.timeout_s:.0f}s; "
                "poll again or restart AEDT before re-submitting",
            )
            return RECOVERY_REQUIRED
        if budget_exceeded():
            self._abort_and_fail(
                f"BUDGET_EXCEEDED: run exceeded max_run_minutes="
                f"{policy.get('max_run_minutes')} before post-processing"
            )
            return FAILED
        extra = list(getattr(self.adapter, "extra_setups", None) or [])
        if extra:
            self._stage("SOLVING_EXTRA", setups=extra)
            for name in extra:
                try:
                    extra_submission = self.adapter.analyze_setup(name) or {}
                    extra_errors = extra_submission.get("native_errors") or []
                    if self._record_engine_failure(extra_errors):
                        return FAILED
                    if extra_submission.get("started") is False and not extra_submission.get("native_blocking"):
                        self._fail(FAILED, f"extra setup {name!r} submission was refused")
                        return FAILED
                    native_errors = native_errors + extra_errors
                    if extra_submission.get("native_blocking") is True:
                        if extra_submission.get("started") is not True:
                            self._fail(
                                FAILED, f"native blocking solve for extra setup {name!r} returned an error",
                                **({"native_errors": extra_errors} if extra_errors else {}),
                            )
                            return FAILED
                        if budget_exceeded():
                            break
                        continue
                    extra_wait = self.adapter.wait_setup(
                        name, self.timeout_s, self.poll_interval_s
                    )
                except (ResourceBusy, MemoryStop) as exc:
                    self._fail(FAILED, exc, submitted=True, reason_code="MEMORY_PROTECTION_STOP"
                               if isinstance(exc, MemoryStop) else "ADDITIONAL_SETUP_HELD")
                    return FAILED
                except Exception as exc:  # noqa: BLE001
                    self._fail(RECOVERY_REQUIRED,
                               f"extra setup {name!r} failed: {exc}")
                    return RECOVERY_REQUIRED
                if extra_wait.get("timed_out"):
                    self._fail(RECOVERY_REQUIRED,
                               f"extra setup {name!r} still solving after "
                               f"{self.timeout_s:.0f}s")
                    return RECOVERY_REQUIRED
            if budget_exceeded():
                self._abort_and_fail(
                    f"BUDGET_EXCEEDED: extra setups exceeded max_run_minutes="
                    f"{policy.get('max_run_minutes')}"
                )
                return FAILED
        return self._finish(poll_count=waited.get("poll_count"), native_errors=native_errors)

    def resume(self, last_stage: str | None = None) -> str:
        """Continue a run after a crash without re-solving.

        Called when the previous process died after the solve. Everything from
        the save/solution-data verification onwards is re-executed; the solve
        itself is never repeated here. If the solve evidence is missing, the
        finish path fails closed instead of pretending the run completed.
        """
        status = str(last_stage or "UNKNOWN")
        if status in TERMINAL:
            return status
        # Keep the pre-crash stage history instead of overwriting it, so the
        # final run log shows SOLVING/SOLVED once and the resumed stages after.
        from .resources import was_interrupted

        try:
            detail = self.store.get_run(self.run_id)
            if not detail:
                raise ValueError("missing run record")
            prior = json.loads(detail.get("notes") or "[]")
            if not isinstance(prior, list) or any(not isinstance(row, dict) for row in prior):
                raise ValueError("invalid stage history")
            self.stage_log = prior
            interrupted = False
            for entry in prior:
                allocation = entry.get("resource_allocation") or {}
                ticket = allocation.get("ticket")
                if allocation.get("ledger_id") and not ticket:
                    raise ValueError("missing resource ticket")
                if ticket and was_interrupted(ticket, allocation.get("ledger_id")):
                    interrupted = True
                    break
        except Exception as exc:  # Evidence and the original ledger must be readable.
            self._fail(RECOVERY_REQUIRED, f"Cannot verify interruption history: {exc}",
                       reason_code="INTERRUPTION_UNCONFIRMED")
            return RECOVERY_REQUIRED
        if interrupted:
            self._fail(FAILED, "MEMORY_PROTECTION_STOP: 本轮已请求停算，禁止恢复验收",
                       reason_code="MEMORY_PROTECTION_STOP", submitted=True)
            return FAILED
        return self._finish(resumed_from=status)

    def _finish(
        self,
        resumed_from: str | None = None,
        *,
        poll_count: int | None = None,
        native_errors: list[str] | None = None,
    ) -> str:
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        try:
            final = self.adapter.finalize()
        except Exception as exc:  # noqa: BLE001
            self._fail(RECOVERY_REQUIRED, f"finalize failed (project may be unsaved): {exc}")
            return RECOVERY_REQUIRED
        if not final.get("saved"):
            self._fail(RECOVERY_REQUIRED, "project was not saved after the solve")
            return RECOVERY_REQUIRED
        if final.get("solution_data_complete") is False:
            self._fail(
                FAILED, "E_SOLVE_NO_DATA: solution data missing for: "
                + ", ".join(final.get("incomplete_setups") or []),
                **({"native_errors": native_errors} if native_errors else {}),
            )
            return FAILED

        if resumed_from is None:
            self._stage("SOLVED", poll_count=poll_count,
                        solution_data_complete=final.get("solution_data_complete"),
                        unverified_setups=final.get("unverified_setups", []))
        extra = {"resumed_from": resumed_from} if resumed_from else {}
        self._stage("EXPORTING", **extra)

        policy = self.spec.get("execution_policy") or {}
        require_convergence = bool(policy.get("require_convergence", True))
        convergence_evidence: dict[str, Any] | None = None
        if require_convergence:
            exporter = getattr(self.adapter, "export_convergence", None)
            if callable(exporter):
                try:
                    convergence = exporter(self.artifact_dir / "convergence.conv")
                except Exception as exc:  # noqa: BLE001
                    self._fail(FAILED, f"convergence export failed (E_NOT_CONVERGED): {exc}")
                    return FAILED
                evidence = (
                    convergence.get("evidence")
                    or convergence.get("evidence_summary")
                    or {}
                )
                convergence_evidence = evidence
                assessment = str(evidence.get("assessment") or "").lower()
                native = evidence.get("native_converged")
                if assessment != "converged" and native is not True:
                    self._fail(
                        FAILED,
                        "adaptive convergence was not proven for this solve "
                        f"(assessment={assessment or 'missing'}, native={native}); "
                        "E_NOT_CONVERGED",
                    )
                    return FAILED
        artifacts: dict[str, Any] = {}
        if self.frequency_ghz is not None:
            artifacts["frequency_ghz"] = float(self.frequency_ghz)
        try:
            # Far fields first: exporting the touchstone changes the design's
            # active solution context, and a far-field report created right
            # after it can come back as an unresolved draft (observed as
            # 'could not resolve the report name').
            # opt-in: only pass the flag when the task asked for it, so adapters that do not
            # support the argument (all the fakes in the tests) keep working unchanged
            farfield_extra = {}
            export_cuts = list(self.cuts)
            want_directivity = bool(
                (self.spec.get("evaluation") or {}).get("include_directivity", False))
            if want_directivity:
                # the design has no DirectivityTotal quantity, so the whole sphere is exported
                # and integrated instead; the gain cuts stay for the usual metrics
                farfield_extra["include_directivity"] = True
                export_cuts = export_cuts + ["sphere_grid"]
            evaluation = self.spec.get("evaluation") or {}
            export_frequencies = self.frequencies
            if evaluation.get("include_realized_gain_grid"):
                from .spec import resolve_frequencies

                export_frequencies = self.frequencies or resolve_frequencies(
                    self.spec, [self.frequency_ghz] if self.frequency_ghz is not None else None)
                farfield_extra["realized_gain_run_id"] = self.run_id
                if evaluation.get("realized_gain_sphere"):
                    farfield_extra["realized_gain_sphere"] = evaluation["realized_gain_sphere"]
            far = _export_with_retry(
                self.adapter.export_farfield,
                self.artifact_dir / "farfield", export_cuts, frequencies=export_frequencies,
                **farfield_extra,
                on_retry=getattr(self.adapter, "reset_connection", None),
            )
            if evaluation.get("include_realized_gain_grid"):
                grid = far.get("realized_gain_grid") or {}
                if grid.get("run_id") != self.run_id or not grid.get("path") or not grid.get("metadata_path"):
                    raise GuardError("missing realized-gain export receipt for this run")
                artifacts["realized_gain_grid"] = grid
            # the discrete sweep can still be solving when the export arrives, and a short
            # touchstone then looks like a one-point band. Retry with a wait before treating it
            # as an export failure: several real runs failed only because the file was early.
            touch = None
            short_attempts = 0
            policy = self.spec.get("execution_policy") or {}
            retries = max(1, int(policy.get("touchstone_retries", 1) or 1))
            retry_delay = float(policy.get("touchstone_retry_delay_s", 15.0) or 15.0)
            for attempt in range(retries):
                touch = _export_with_retry(
                    self.adapter.export_touchstone, self.artifact_dir / "result.s1p",
                    on_retry=getattr(self.adapter, "reset_connection", None),
                )
                attempt_details = (touch or {}).get("details") or {}
                attempt_rows = attempt_details.get("row_count")
                attempt_expected = attempt_details.get("expected_rows")
                enough = (isinstance(attempt_rows, int)
                          and (attempt_rows >= 3)
                          and not (isinstance(attempt_expected, int) and 0 < attempt_expected
                                   and attempt_rows < attempt_expected))
                if enough:
                    if attempt:
                        touch.setdefault("details", {})["incomplete_attempts"] = short_attempts
                    break
                short_attempts += 1
                if attempt + 1 < retries:
                    self.sleep(retry_delay)
            artifacts["s11"] = str(touch.get("path") or self.artifact_dir / "result.s1p")
            # A swept run must export a curve. A single-row touchstone used to
            # slip through and made every bandwidth metric silently read 0 GHz,
            # which looks like a design result instead of an export failure.
            details = touch.get("details") or {}
            rows = details.get("row_count")
            sweep_name = getattr(self.adapter, "sweep_name", None)
            expected = details.get("expected_rows")
            if (sweep_name and isinstance(rows, int) and isinstance(expected, int)
                    and 0 < expected and rows < expected):
                raise GuardError(
                    "E_SWEEP_EXPORT_INCOMPLETE: touchstone for sweep %r has %d of %d "
                    "requested rows" % (sweep_name, rows, expected)
                )
            if sweep_name and isinstance(rows, int) and rows < 3:
                raise GuardError(
                    "E_SWEEP_EXPORT_INCOMPLETE: touchstone for sweep %r has %d row(s) "
                    "after %s attempt(s); refusing to report a bandwidth"
                    % (sweep_name, rows, details.get("attempts"))
                )
            by_frequency: dict[str, dict[str, str]] = {}
            singles: dict[str, str] = {}
            for name, info in (far.get("cuts") or {}).items():
                base, _, label = str(name).partition("@")
                path = info.get("path")
                if not path:
                    continue
                if label:
                    key = label.replace("GHz", "").strip()
                    slot = by_frequency.setdefault(key, {})
                    if base.startswith("sphere_grid"):
                        slot["sphere_grid"] = path
                    elif base.startswith("theta"):
                        slot["theta"] = path
                        # the directivity is exported as its own report file, so hand it to
                        # the evaluator alongside the gain cut it belongs to
                        if info.get("directivity_path"):
                            slot["theta_directivity"] = info["directivity_path"]
                    elif base.startswith("phi"):
                        slot["phi"] = path
                else:
                    singles[base] = path
            if by_frequency:
                artifacts["farfield"] = by_frequency
            theta = {name: path for name, path in singles.items() if name.startswith("theta")}
            phi = {name: path for name, path in singles.items() if name.startswith("phi")}
            if theta:
                artifacts["theta_cuts"] = theta
            if phi:
                artifacts["phi_cut"] = next(iter(phi.values()))
        except Exception as exc:  # noqa: BLE001
            self._fail(FAILED, f"export failed: {exc}")
            return FAILED

        self._stage("VALIDATING")
        if self.evaluator is None:
            from .evaluator import evaluate as evaluator  # noqa: PLC0415
        else:
            evaluator = self.evaluator
        try:
            result = evaluator(artifacts, self.spec)
        except Exception as exc:  # noqa: BLE001
            self._fail(FAILED, f"evaluation failed: {exc}")
            return FAILED
        self.store.add_metrics(self.run_id, named_metrics(result, self.spec),
                               hard_results(result, self.spec))
        detail = {
            "feasible": bool(result.get("feasible")),
            "invalid": result.get("invalid"),
            "unmet": result.get("unmet"),
            "artifacts": artifacts,
            "convergence": convergence_evidence,
        }
        self._stage("COMPLETED", **detail)
        if self.on_completed is not None:
            try:
                self.on_completed({
                    "run_id": self.run_id,
                    "feasible": bool(result.get("feasible")),
                    "metrics": named_metrics(result, self.spec),
                    "params": self.params,
                    "artifacts": artifacts,
                    "convergence": convergence_evidence,
                })
            except Exception:  # noqa: BLE001 - archiving must not fail the run
                pass
        return "COMPLETED"





