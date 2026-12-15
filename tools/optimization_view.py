# -*- coding: utf-8 -*-
"""Read optimisation provenance for the approver GUI.

The guard appends one JSON line per approved-builder run. The GUI shows whether
the recent work came from aster (source=aster / optimizer=aster) or from a
manual run, and whether the campaign passed the completion gate.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from guard_file_lock import file_lock

MANIFEST_NAME = "optimization_manifest.json"
GATE_NAME = "optimization_gate.json"


def state_dir() -> Path:
    override = os.environ.get("AEDT_MCP_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "ansys-aedt-mcp"


def provenance_path() -> Path:
    override = os.environ.get("AEDT_OPTIMIZATION_PROVENANCE", "").strip()
    if override:
        return Path(override).expanduser()
    return state_dir() / "optimization_runs.jsonl"


def _index_path(source: Path) -> Path:
    # State directories can be shared by multiple Windows users.
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home()
    key = hashlib.sha256(os.fsencode(os.path.normcase(source))).hexdigest()[:24]
    return Path(base) / "ansys-aedt-mcp" / "approver" / f"hidden-runs-{key}.json"


def _hidden(index: Path) -> set[str]:
    try:
        ids = json.loads(index.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except ValueError as exc:
        raise ValueError("无法解析本账号的运行记录索引。") from exc
    if not isinstance(ids, list) or not all(isinstance(key, str) and len(key) == 64 for key in ids):
        raise ValueError("本账号的运行记录索引格式无效。")
    return set(ids)


def _backwards(handle: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """Read the append-only log from a fixed end, keeping the overview poll cheap."""
    cursor = handle.seek(0, os.SEEK_END)
    carry = b""
    while cursor:
        size = min(cursor, 65536)
        cursor -= size
        handle.seek(cursor)
        chunk = handle.read(size)
        if len(chunk) != size:
            raise OSError("运行日志已变更，请刷新后重试。")
        block = chunk + carry
        end = len(block)
        while (start := block.rfind(b"\n", 0, end)) >= 0:
            yield cursor + start + 1, block[start + 1 : end]
            end = start
        carry = block[:end]
    if carry:
        yield 0, carry


def _visible(source: Path, hidden: set[str]) -> Iterator[dict[str, Any]]:
    with source.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        # A run ID and second-resolution time can repeat. The file identity,
        # byte offset and original line distinguish even identical events.
        identity = (os.path.normcase(source), stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", 0))
        prefix = hashlib.sha256(repr(identity).encode("utf-8"))
        for offset, raw in _backwards(handle):
            line = raw.rstrip(b"\r")
            if not line:
                continue
            digest = prefix.copy()
            digest.update(offset.to_bytes(8, "little"))
            digest.update(line)
            key = digest.hexdigest()
            if key in hidden:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                row["_view_id"] = key
                yield row


def read_recent(limit: int | None = 200) -> list[dict[str, Any]]:
    source = provenance_path().resolve()
    rows = []
    try:
        for row in _visible(source, _hidden(_index_path(source))):
            rows.append(row)
            if limit is not None and len(rows) >= max(1, int(limit)):
                break
    except FileNotFoundError:
        return []
    return rows


def remove_runs(rows: list[dict[str, Any]]) -> int:
    """Remove only these displayed events from the current user's view."""
    if not rows:
        return 0
    selected = {}
    for row in rows:
        key = row.get("_view_id")
        if not isinstance(key, str) or not key or (key in selected and selected[key] != row):
            raise ValueError("无法确认运行记录，请刷新后重试。")
        selected[key] = row
    source = provenance_path().resolve()
    index = _index_path(source)
    try:
        with file_lock(index.with_suffix(".lock")):
            hidden = _hidden(index)
            remaining = set(selected)
            for current in _visible(source, hidden):
                key = current["_view_id"]
                if key in remaining and selected[key] == current:
                    remaining.remove(key)
                    if not remaining:
                        break
            if remaining:
                raise ValueError("所选运行记录已变更或删除，请刷新后重新选择。")
            fd, name = tempfile.mkstemp(dir=index.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(sorted(hidden.union(selected)), handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, index)
            finally:
                Path(name).unlink(missing_ok=True)
    except OSError as exc:
        raise OSError("无法读取运行日志或保存本账号的运行记录索引，请检查文件权限。") from exc
    return len(selected)


def is_optimizer_run(row: dict[str, Any]) -> bool:
    return (
        str(row.get("source") or "").lower() in {"aster", "optimizer"}
        or str(row.get("optimizer") or "").lower() == "aster"
    )


_IN_PROGRESS = {
    "waiting_for_approval": "等待审批",
    "waiting_for_preflight": "预检受阻",
    "running": "运行中",
}


def gate_label(gate: dict[str, Any]) -> str:
    """Keep the live campaign state separate from each immutable Builder event."""
    status = str(gate.get("campaign_status") or "")
    if status in _IN_PROGRESS:
        return _IN_PROGRESS[status]
    return "PASS" if gate.get("passed") is True else "未完成"


def gate_for_campaign(campaign_dir: str, *, campaign_id: str = "") -> dict[str, Any]:
    """Read Aster's current campaign status before trusting its last completion gate."""
    if not campaign_dir:
        return {"available": False, "passed": False, "missing": ["campaign_dir"]}
    root = Path(campaign_dir)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("invalid campaign manifest")
    except FileNotFoundError:
        manifest = {}  # Earlier installations can have a standalone gate.
    except (OSError, ValueError):
        return {"available": False, "passed": False, "missing": [MANIFEST_NAME]}

    mismatched = {"available": False, "passed": False, "missing": ["matching_campaign_id"]}
    if campaign_id and manifest.get("campaign_id") and campaign_id != manifest["campaign_id"]:
        return mismatched
    status = str(manifest.get("status") or "").strip().lower()
    # Aster writes the current status before regenerating the gate. A paused
    # campaign can already have a feasible design and a nonempty Pareto front.
    # Only current submission state matters. Past refusals remain in runs.
    if manifest.get("pending_candidate_id"):
        status = "running"
    if status in _IN_PROGRESS or status == "failed":
        check = "no_pending_submission" if status.startswith("waiting_for_") else "completed"
        return {"available": True, "passed": False, "source": "manifest",
                "campaign_status": status, "checks": {check: False}, "missing": [check]}

    try:
        data = json.loads((root / GATE_NAME).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or type(data.get("passed")) is not bool:
            raise ValueError("invalid campaign gate")
        expected = campaign_id or manifest.get("campaign_id")
        if expected and data.get("campaign_id") and expected != data["campaign_id"]:
            return mismatched
        return {**data, "available": True, "campaign_status": status}
    except FileNotFoundError:
        if not manifest:
            return {"available": False, "passed": False, "missing": [GATE_NAME]}
    except (OSError, ValueError):
        return {"available": False, "passed": False, "missing": [GATE_NAME]}

    runs = manifest.get("runs")
    acceptance = manifest.get("acceptance")
    checks = {
        "manifest": True,
        "optimizer": str(manifest.get("optimizer") or "").lower() == "aster",
        "source": str(manifest.get("source") or "").lower() in {"aster", "optimizer"},
        "completed_runs": isinstance(runs, list) and any(
            str(row.get("status") or "").upper() == "COMPLETED"
            for row in runs
            if isinstance(row, dict)
        ),
        "pareto": bool(manifest.get("pareto")),
        "acceptance": isinstance(acceptance, dict) and acceptance.get("passed") is True,
    }
    missing = [name for name, passed in checks.items() if not passed]
    return {
        "available": True,
        "passed": all(checks.values()),
        "checks": checks,
        "missing": missing,
        "source": "manifest",
        "campaign_status": status,
    }
