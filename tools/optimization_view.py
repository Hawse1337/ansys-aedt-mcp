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


def gate_for_campaign(campaign_dir: str) -> dict[str, Any]:
    """Read a gate written by antopt.optimization_gate; never raises."""
    if not campaign_dir:
        return {"available": False, "passed": False, "missing": ["campaign_dir"]}
    root = Path(campaign_dir)
    gate_path = root / GATE_NAME
    if gate_path.is_file():
        try:
            data = json.loads(gate_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("available", True)
                return data
        except (OSError, ValueError):
            pass
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"available": False, "passed": False, "missing": ["optimization_gate.json"]}
    checks = {
        "manifest": True,
        "optimizer": str(manifest.get("optimizer") or "").lower() == "aster",
        "source": str(manifest.get("source") or "").lower() in {"aster", "optimizer"},
        "completed_runs": any(
            str(row.get("status") or "").upper() == "COMPLETED"
            for row in (manifest.get("runs") or [])
            if isinstance(row, dict)
        ),
        "pareto": bool(manifest.get("pareto")),
        "acceptance": bool(manifest.get("acceptance"))
        and (not isinstance(manifest.get("acceptance"), dict) or bool(manifest["acceptance"].get("passed"))),
    }
    missing = [name for name, passed in checks.items() if not passed]
    return {
        "available": True,
        "passed": all(checks.values()),
        "checks": checks,
        "missing": missing,
        "source": "manifest",
    }
