"""Resident run daemon primitives: filesystem queue, heartbeat, singleton, recovery.

The daemon owns guarded runs so that an MCP restart does not strand them. It
communicates through plain files inside the campaign directory (no sockets, no
ports), which keeps it inspectable and robust across crashes:

    <campaign>/daemon/requests/<run_id>.json   queued run request
    <campaign>/daemon/claims/<run_id>.json     claim marker (one daemon per run)
    <campaign>/daemon/heartbeat.json           {pid, started_utc, updated_utc, current_run}
    <campaign>/daemon/daemon.lock              singleton lock (process identity)
    <campaign>/daemon/daemon.log               stdout/stderr of the daemon
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from guard_file_lock import file_lock

TERMINAL_STATUSES = {"COMPLETED", "FAILED", "BUDGET_EXCEEDED", "RECOVERY_REQUIRED"}
HEARTBEAT_FRESH_S = 30.0
RECOVERY_WAIT_S = 300.0


def spec_digest(spec: dict[str, Any]) -> str:
    """Bind the queued request to the submitted specification, independent of formatting."""
    content = json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def _process_identity() -> dict[str, Any]:
    import psutil

    return {"pid": os.getpid(), "create_time": psutil.Process().create_time()}


def _owner_alive(info: dict[str, Any]) -> bool:
    import psutil

    pid = info.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    try:
        process = psutil.Process(pid)
        created = info.get("create_time")
        return created is None or abs(process.create_time() - created) < .01
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        # Inability to inspect another user's process is not proof that it exited.
        return True


def _claim_locked(path: Path, at: str | float) -> bool:
    """Caller holds claims.lock. Only an absent marker or a proven dead owner is safe."""
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return False
    else:
        if not isinstance(info, dict) or type(info.get("pid")) is not int or info["pid"] <= 0:
            return False
        created = info.get("create_time")
        if created is not None and (type(created) not in (int, float) or not math.isfinite(created) or created <= 0):
            return False
        if _owner_alive(info):
            return False
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({**_process_identity(), "at": at}), encoding="utf-8")
    os.replace(tmp, path)
    return True


def _release_locked(path: Path) -> None:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if isinstance(info, dict) and info.get("pid") == os.getpid() and _owner_alive(info):
        path.unlink(missing_ok=True)


class DaemonPaths:
    def __init__(self, campaign_dir: str | Path):
        self.root = Path(campaign_dir).expanduser().resolve()
        self.daemon_dir = self.root / "daemon"
        self.requests = self.daemon_dir / "requests"
        self.claims = self.daemon_dir / "claims"
        self.heartbeat = self.daemon_dir / "heartbeat.json"
        self.lock = self.daemon_dir / "daemon.lock"
        self.log = self.daemon_dir / "daemon.log"

    def ensure(self) -> "DaemonPaths":
        self.requests.mkdir(parents=True, exist_ok=True)
        self.claims.mkdir(parents=True, exist_ok=True)
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        return self

    # -------------------------------------------------------------- requests
    def request_path(self, run_id: str) -> Path:
        return self.requests / f"{run_id}.json"

    def write_request(self, payload: dict[str, Any]) -> Path:
        self.ensure()
        path = self.request_path(str(payload["run_id"]))
        # A daemon can poll concurrently. Publish the complete JSON in one rename.
        data = json.dumps(payload, indent=2, ensure_ascii=False)
        handle = tempfile.NamedTemporaryFile(dir=self.requests, mode="w", encoding="utf-8", delete=False)
        tmp = Path(handle.name)
        try:
            with handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return path

    def list_requests(self) -> list[tuple[str, dict[str, Any]]]:
        if not self.requests.is_dir():
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(self.requests.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            out.append((path.stem, payload))
        return out

    def drop_request(self, run_id: str) -> None:
        try:
            self.request_path(run_id).unlink()
        except FileNotFoundError:
            pass

    # ---------------------------------------------------------------- claims
    def claim(self, run_id: str, *, require_request: bool = False) -> bool:
        self.ensure()
        # Serialize reads with creation and stale-owner replacement. In particular,
        # an empty, half-written claim must never look like a dead owner.
        with file_lock(self.daemon_dir / "claims.lock"):
            if require_request and not self.request_path(run_id).is_file():
                return False
            return _claim_locked(self.claims / f"{run_id}.json", _now())

    def release(self, run_id: str) -> None:
        with file_lock(self.daemon_dir / "claims.lock"):
            _release_locked(self.claims / f"{run_id}.json")

    # ------------------------------------------------------------ heartbeat
    def write_heartbeat(self, *, current_run: str | None = None) -> None:
        self.ensure()
        payload = {
            **_process_identity(),
            "started_utc": getattr(self, "_started", None) or _now(),
            "updated_utc": _now(),
            "current_run": current_run,
            "updated_ts": _now_ts(),
        }
        if not getattr(self, "_started", None):
            self._started = payload["started_utc"]
        tmp = self.heartbeat.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.heartbeat)

    @contextmanager
    def busy(self, run_id: str):
        """Keep the daemon discoverable while the worker blocks in a long solve."""
        self.write_heartbeat(current_run=run_id)
        stop = threading.Event()

        def refresh():
            while not stop.wait(HEARTBEAT_FRESH_S / 3):
                try:
                    self.write_heartbeat(current_run=run_id)
                except OSError:
                    continue

        thread = threading.Thread(target=refresh, name="guard-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def read_heartbeat(self) -> dict[str, Any] | None:
        if not self.heartbeat.is_file():
            return None
        try:
            return json.loads(self.heartbeat.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def alive(self, max_age_s: float = HEARTBEAT_FRESH_S) -> dict[str, Any]:
        info = self.read_heartbeat()
        if not info:
            return {"alive": False, "reason": "no_heartbeat", "pid": None}
        pid = int(info.get("pid") or 0)
        updated = float(info.get("updated_ts") or 0.0)
        age = _now_ts() - updated
        if not _owner_alive(info):
            return {"alive": False, "reason": "owner_dead", "pid": pid, "age_s": round(age, 1)}
        if age > max_age_s:
            return {"alive": False, "reason": "heartbeat_stale", "pid": pid, "age_s": round(age, 1)}
        return {"alive": True, "reason": "ok", "pid": pid, "age_s": round(age, 1),
                "current_run": info.get("current_run")}

    # -------------------------------------------------------------- singleton
    def acquire_singleton(self) -> bool:
        """Serialize stale recovery and creation. Long solves never lose ownership by age."""
        self.ensure()
        with file_lock(self.daemon_dir / "claims.lock"):
            return _claim_locked(self.lock, _now_ts())

    def release_singleton(self) -> None:
        with file_lock(self.daemon_dir / "claims.lock"):
            _release_locked(self.lock)


class RunDaemon:
    """Process one queued request at a time and recover interrupted runs."""

    def __init__(
        self,
        campaign_dir: str | Path,
        *,
        store_factory: Callable[[Path], Any],
        spec_loader: Callable[[Path], dict[str, Any]],
        adapter_factory: Callable[[dict[str, Any]], Any],
        runner_factory: Callable[..., Any],
        project: str | None = None,
    ):
        self.paths = DaemonPaths(campaign_dir).ensure()
        self.store_factory = store_factory
        self.spec_loader = spec_loader
        self.adapter_factory = adapter_factory
        self.runner_factory = runner_factory
        self.project = project

    # ---------------------------------------------------------------- helpers
    def _open_store(self):
        return self.store_factory(self.paths.root / "campaign.sqlite")

    @staticmethod
    def _stage_log(detail: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            note = json.loads(detail.get("notes") or "[]")
        except (TypeError, ValueError):
            return []
        return [entry for entry in note if isinstance(entry, dict)] if isinstance(note, list) else []

    @classmethod
    def _last_stage(cls, detail: dict[str, Any]) -> str:
        return next((entry["stage"] for entry in reversed(cls._stage_log(detail)) if entry.get("stage")),
                    str(detail.get("status") or "CREATED"))

    @staticmethod
    def _wait_if_solving(adapter: Any, timeout_s: float, poll_interval_s: float) -> bool:
        """A crashed submission can still be active. Never finalize on a timeout."""
        try:
            observed = adapter.wait(min(float(timeout_s), RECOVERY_WAIT_S), max(poll_interval_s, 2.0))
            return observed.get("running") is False and not observed.get("timed_out")
        except Exception:  # Lost connection, unsupported query or malformed response.
            return False

    @staticmethod
    def _stop(store, detail, reason: str, message: str) -> dict[str, Any]:
        pending = detail["status"] == "CREATED"
        status = "FAILED" if pending else "RECOVERY_REQUIRED"
        log = RunDaemon._stage_log(detail)
        log.append({"stage": status, "reason_code": reason, "error": message,
                    **({"submitted": False} if pending else {})})
        store.set_status(detail["run_id"], status, notes=json.dumps(log, ensure_ascii=False))
        return {"run_id": detail["run_id"], "status": status, "reason_code": reason}

    def _execute(self, store, detail, payload):
        run_id = detail["run_id"]
        spec = self.spec_loader(self.paths.root / "design_spec.json")
        if (payload.get("run_id") != run_id
                or detail.get("spec_version", spec.get("version")) != spec.get("version")
                or payload.get("spec_version", spec.get("version")) != spec.get("version")
                or ("spec_sha256" in payload and payload["spec_sha256"] != spec_digest(spec))):
            return self._stop(store, detail, "SPEC_MISMATCH", "Request identity or specification changed")
        timeout = float(payload.get("timeout_s") or 3600.0)
        interval = float(payload.get("poll_interval_s") or 5.0)
        artifact_dir = Path(detail.get("artifact_dir") or self.paths.root / "runs" / run_id / "artifacts")
        resume = detail["status"] != "CREATED"
        if resume:
            last = self._last_stage(detail)
            if (last not in {"SOLVING", "SOLVED", "EXPORTING", "VALIDATING"} or detail["status"] != last
                    or (last == "SOLVING" and (payload.get("extra_setups")
                                               or (detail.get("params") or {}).get("extra_setups")))
                    or any(row.get("stage") == "SOLVING" and row.get("started") is False
                           for row in self._stage_log(detail))):
                return self._stop(store, detail, "SUBMISSION_UNCONFIRMED", "Cannot confirm all setups were submitted")
        adapter = self.adapter_factory(payload)
        if resume and last == "SOLVING" and not self._wait_if_solving(adapter, timeout, interval):
            return self._stop(store, detail, "SOLVE_UNCONFIRMED", "Solver was not confirmed idle")
        runner = self.runner_factory(
            store=store, adapter=adapter, spec=spec, run_id=run_id, artifact_dir=artifact_dir,
            params=payload.get("params") or {}, cuts=payload.get("cuts") or ["theta_phi0", "phi_theta90"],
            timeout_s=timeout, poll_interval_s=interval, frequency_ghz=payload.get("frequency_ghz"),
            frequencies=payload.get("frequencies_ghz"),
        )
        if resume:
            return {"run_id": run_id, "status": runner.resume(last), "resumed_from": last}
        return {"run_id": run_id, "status": runner.run()}

    def _orphan_payload(self, detail):
        """Recover submitted cuts, frequencies and setups without guessing a new target."""
        run_id = detail["run_id"]
        params = detail.get("params") or {}
        source = self.paths.root / "runs" / run_id / "run.json"
        try:
            original = json.loads(source.read_text(encoding="utf-8"))
        except FileNotFoundError:
            original = {}  # Legacy runs may only have a SQLite record.
        if not isinstance(original, dict):
            raise ValueError("invalid run metadata")
        payload = {k: original[k] for k in (
            "spec_version", "spec_sha256", "cuts", "sweep_name", "frequency_ghz",
            "frequencies_ghz", "solver_settings",
        ) if k in original}
        for label in ("project", "design", "setup"):
            key = label + "_name"
            if label in original and key in params and original[label] != params[key]:
                raise ValueError(f"run.json and database disagree on {key}")
            payload[key] = original.get(label, params.get(key))
        payload.update(run_id=original.get("run_id", run_id), pid=params.get("pid"), port=params.get("port"),
                       params=original.get("params", params), setup_name=payload["setup_name"] or "Setup1",
                       extra_setups=original.get("extra_setups", params.get("extra_setups")),
                       farfield_setup_name=original.get("farfield_setup_name", params.get("farfield_setup_name")))
        return payload

    def recover(self) -> list[dict[str, Any]]:
        """Handle orphaned non-terminal runs. Queued runs retain their original payload."""
        recovered = []
        store = self._open_store()
        try:
            runs = store.list_runs(self.project, limit=50) if hasattr(store, "list_runs") else []
            for run in runs:
                run_id = run["run_id"]
                if run.get("status") in TERMINAL_STATUSES or run.get("status") == "CREATED":
                    continue
                if self.paths.request_path(run_id).exists() or not self.paths.claim(run_id):
                    continue
                try:
                    # The previous owner may have completed between list_runs and claim.
                    detail = store.get_run(run_id)
                    if (not detail or detail.get("status") in TERMINAL_STATUSES
                            or detail.get("status") == "CREATED" or self.paths.request_path(run_id).exists()):
                        continue
                    try:
                        payload = self._orphan_payload(detail)
                    except (OSError, ValueError) as exc:
                        recovered.append(self._stop(store, detail, "METADATA_ERROR", str(exc)[:600]))
                        continue
                    with self.paths.busy(run_id):
                        recovered.append(self._execute(store, detail, payload))
                finally:
                    self.paths.release(run_id)
        finally:
            store.close()
        return recovered

    def poll_once(self) -> dict[str, Any] | None:
        skipped = None
        for run_id, payload in self.paths.list_requests():
            if not self.paths.claim(run_id, require_request=True):
                skipped = {"run_id": run_id, "status": "skipped_claimed"}
                continue
            try:
                store = self._open_store()
                try:
                    detail = store.get_run(run_id)
                    if not detail or not detail.get("status"):
                        # A request file alone never authorizes a new submission.
                        skipped = {"run_id": run_id, "status": "skipped_missing"}
                        continue
                    if detail["status"] in TERMINAL_STATUSES:
                        result = {"run_id": run_id, "status": detail["status"], "skipped_terminal": True}
                    else:
                        with self.paths.busy(run_id):
                            result = self._execute(store, detail, payload)
                finally:
                    store.close()
                # Keep the original request on unexpected errors to recover its exact
                # PID, setup and frequencies. Only a confirmed outcome consumes it.
                self.paths.drop_request(run_id)
                return result
            finally:
                self.paths.release(run_id)
        return skipped

    def serve(self, poll_interval_s: float = 2.0, once: bool = False,
              max_seconds: float | None = None) -> None:
        started = time.monotonic()
        while True:
            self.paths.write_heartbeat()
            for item in self.recover():
                print(f"[daemon] recovered {item}", flush=True)
            result = self.poll_once()
            if result and result["status"] not in {"skipped_claimed", "skipped_missing"}:
                print(f"[daemon] {result}", flush=True)
                continue
            if once:
                return
            if max_seconds is not None and time.monotonic() - started >= max_seconds:
                return
            time.sleep(poll_interval_s)





