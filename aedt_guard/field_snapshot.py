"""Clone a closed AEDT project and its saved results for offline field export."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import NamedTuple

import psutil


class _Stamp(NamedTuple):
    directory: bool
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _stamp(path: Path) -> _Stamp:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"Links and reparse points are not allowed in a field snapshot: {path}")
    directory = stat.S_ISDIR(info.st_mode)
    if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError(f"Expected an ordinary, unlinked file: {path}")
    return _Stamp(directory, info.st_dev, info.st_ino, info.st_size,
                  info.st_mtime_ns, info.st_ctime_ns)


def _check_parents(path: Path) -> None:
    for parent in reversed(path.parents):
        if not _stamp(parent).directory:
            raise ValueError(f"Expected a local directory: {parent}")


def _check_path(path: Path) -> None:
    if (not path.is_absolute() or ".." in path.parts or path.as_posix().startswith("//")
            or any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:])):
        raise ValueError(f"Expected an absolute local path without traversal: {path}")
    if os.name == "nt":
        from ctypes import windll

        # A drive letter can also be mapped to a network share.
        if windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):
            raise ValueError(f"Expected a local drive: {path}")


def ensure_local_path(path: Path) -> Path:
    """Validate an existing path component by component before resolving it."""
    _check_path(path)
    _check_parents(path)
    _stamp(path)
    return path.resolve(strict=True)


def check_export_paths(*, project_path: str, output_dir: str, points_file: str | None) -> None:
    """Keep inputs and outputs local and outside the operator's state directory."""
    from aedt_guard.managed import state_dir

    state = state_dir().resolve()
    for raw in (project_path, output_dir, points_file):
        if raw is None:
            continue
        path = Path(raw)
        _check_path(path)
        if path.is_relative_to(state) or (ensure_local_path(path.parent) / path.name).is_relative_to(state):
            raise ValueError("Field export cannot use the guard state directory")


def _check_output(path: Path) -> None:
    if any(part.casefold().endswith(".aedtresults") for part in path.parts):
        raise ValueError(f"Field export output must be outside all .aedtresults directories: {path}")
    if re.search(r"\.aedt(?:\.|$)", path.name, re.IGNORECASE):
        raise ValueError(f"Reserved AEDT project, autosave or lock name: {path.name}")


def create_output_directory(output_dir: str) -> Path:
    """Create just the final component of a local path, never reuse an existing directory."""
    path = Path(output_dir)
    _check_path(path)
    parent = ensure_local_path(path.parent)
    output = parent / path.name
    _check_output(output)
    output.mkdir()
    return output


def _lock_owner(data: bytes) -> int:
    """Read one unambiguous top-level AEDT owner, including nested stub metadata."""
    text = data.decode("utf-8-sig").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (not lines or lines[0] != "$begin 'ConnectionParameters'"
            or lines[-1] != "$end 'ConnectionParameters'"
            or text.casefold().count("desktopprocessid") != 1):
        raise ValueError("Invalid AEDT lock header or owner count")
    blocks = []
    owner = None
    for line in lines[1:-1]:
        if line.startswith("$"):
            marker = re.fullmatch(r"\$(begin|end) '([^']+)'", line)
            if not marker or marker[2] == "ConnectionParameters":
                raise ValueError("Invalid AEDT lock section")
            if marker[1] == "begin":
                blocks.append(marker[2])
            elif not blocks or blocks.pop() != marker[2]:
                raise ValueError("Unbalanced AEDT lock sections")
        elif not blocks and (match := re.fullmatch(r"DesktopProcessID\s*=\s*([1-9][0-9]{0,9})", line)):
            owner = int(match[1])
        elif line.casefold().startswith("procid") and (
            owner is None or not re.fullmatch(rf"ProcID\s*=\s*{owner}", line)
        ):
            raise ValueError("Conflicting AEDT lock owner")
    if blocks or owner is None or owner > 0x7FFFFFFF:
        raise ValueError("Invalid AEDT lock owner")
    return owner


def _unlocked(project: Path) -> dict:
    """An abandoned local lock can be observed, but never removed or copied."""
    lock = project.with_name(project.name + ".lock")
    try:
        item = _stamp(lock)
    except FileNotFoundError:
        return {"status": "absent"}
    if item.directory or not 0 < item.size <= 65536:
        raise ValueError(f"Source project is locked with unknown owner: {lock}")
    raw = io.BytesIO()
    digest = _digest(lock, item, raw)
    try:
        owner = _lock_owner(raw.getvalue())
        exists = psutil.pid_exists(owner)
    except (ValueError, OverflowError, OSError, psutil.Error) as exc:
        raise ValueError(f"Source project is locked with unknown owner: {lock}") from exc
    if exists is not False:
        raise ValueError(f"Source project is locked by PID {owner}: {lock}")
    return {"status": "stale", "desktop_process_id": owner,
            "sha256": digest, "identity": list(item)}


def _inventory(results: Path) -> dict[Path, _Stamp]:
    _check_parents(results)
    if not _stamp(results).directory:
        raise ValueError(f"Expected a saved .aedtresults directory: {results}")
    entries = {}
    pending = [results]
    while pending:
        path = pending.pop()
        item = _stamp(path)
        entries[path.relative_to(results)] = item
        if item.directory:
            pending.extend(sorted(path.iterdir(), key=lambda p: p.name, reverse=True))
    if not any(not item.directory and item.size for item in entries.values()):
        raise ValueError(f"No nonempty saved result files in {results}")
    return entries


def _metadata_digest(entries: dict[Path, _Stamp]) -> str:
    digest = hashlib.sha256()
    for name, item in entries.items():
        digest.update(json.dumps([name.as_posix(), item]).encode("ascii"))
    return digest.hexdigest()


def _discard(path: Path, identity: _Stamp) -> None:
    # Only undo entries created by this call. Never recursively delete a tree.
    try:
        _check_parents(path)
        if _stamp(path)[:3] == identity[:3]:
            if identity.directory:
                path.rmdir()
            else:
                path.unlink()
    except (OSError, ValueError):
        pass


def _digest(path: Path, expected: _Stamp, destination=None) -> str:
    _check_parents(path)
    if _stamp(path) != expected:
        raise ValueError(f"File changed before reading: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != (expected.device, expected.inode):
            raise ValueError(f"File identity changed: {path}")
        remaining = expected.size
        while remaining:
            block = stream.read(min(4 * 1024 * 1024, remaining))
            if not block:
                raise ValueError(f"File truncated while reading: {path}")
            remaining -= len(block)
            digest.update(block)
            if destination is not None:
                destination.write(block)
    if _stamp(path) != expected:
        raise ValueError(f"File changed while reading: {path}")
    return digest.hexdigest()


def _restore_mtime(dst: Path, item: _Stamp) -> None:
    # Keep project/result chronology. AEDT can use the project mtime for cache lookup.
    _check_parents(dst)
    _stamp(dst)
    os.utime(dst, ns=(dst.lstat().st_atime_ns, item.mtime_ns),
             follow_symlinks=os.utime not in os.supports_follow_symlinks)


def _copy_file(src: Path, dst: Path, item: _Stamp, rollback: ExitStack) -> str:
    _check_parents(dst)
    with dst.open("xb") as target:
        rollback.callback(_discard, dst, _stamp(dst))
        digest = _digest(src, item, target)
    if _digest(dst, _stamp(dst)) != digest:
        raise ValueError(f"Snapshot SHA-256 verification failed: {dst}")
    _restore_mtime(dst, item)
    return digest


def verify_snapshot_source(provenance: dict) -> None:
    """Recheck the project hash and results metadata without rereading large field files."""
    project = ensure_local_path(Path(provenance["source_project"]))
    if _unlocked(project) != provenance["source_lock"]:
        raise ValueError(f"Source lock changed during field export: {project}")
    if _digest(project, _stamp(project)) != provenance["source_project_sha256"]:
        raise ValueError(f"Source project changed during field export: {project}")
    results = project.with_suffix(".aedtresults")
    if (provenance["source_results"] is not None
            and _metadata_digest(_inventory(results)) != provenance["source_results_metadata_sha256"]):
        raise ValueError(f"Source results changed during field export: {results}")
    if _unlocked(project) != provenance["source_lock"]:
        raise ValueError(f"Source lock changed during field export: {project}")


def snapshot_project(project_path: str, output_dir: Path,
                     expected_project_sha256: str | None = None, *,
                     include_results: bool = True) -> tuple[Path, dict]:
    """Return an independent copy. The caller must supply a new, empty output directory."""
    project = ensure_local_path(Path(project_path))
    output = ensure_local_path(Path(output_dir))
    _check_output(output)
    project_stamp = _stamp(project)
    if project.suffix.lower() != ".aedt" or project_stamp.directory or not project_stamp.size:
        raise ValueError("An existing nonempty .aedt project file is required.")
    source_lock = _unlocked(project)
    results = project.with_suffix(".aedtresults")
    if project.is_relative_to(output):
        raise ValueError("Snapshot output must not overlap the source project or results.")
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("Snapshot output must be an empty directory.")
    entries = _inventory(results) if include_results else {}
    sizes = [item.size for item in entries.values() if not item.directory]
    result_bytes = sum(sizes)
    if project_stamp.size + result_bytes > shutil.disk_usage(output).free:
        raise ValueError("Insufficient free space for the project and its saved results.")

    root = output / "snapshot"
    clone = root / project.name
    cloned_results = root / results.name
    with ExitStack() as rollback:
        _check_parents(root)
        root.mkdir()
        rollback.callback(_discard, root, _stamp(root))
        project_hash = _copy_file(project, clone, project_stamp, rollback)
        if expected_project_sha256 is not None and project_hash != expected_project_sha256.lower():
            raise ValueError("Source project SHA-256 does not match expected_project_sha256.")
        digest = hashlib.sha256()
        for name, item in entries.items():
            dst = cloned_results / name
            if item.directory:
                _check_parents(dst)
                dst.mkdir()
                rollback.callback(_discard, dst, _stamp(dst))
                content_hash = None
            else:
                content_hash = _copy_file(results / name, dst, item, rollback)
            digest.update(json.dumps([name.as_posix(), content_hash]).encode("ascii"))
        # Creating each child changes its parent. Restore directories bottom-up.
        for name, item in reversed(entries.items()):
            if item.directory:
                _restore_mtime(cloned_results / name, item)
        provenance = {
            "is_snapshot": True,
            "source_project": str(project),
            "source_project_sha256": project_hash,
            "source_lock": source_lock,
            "source_results": str(results) if include_results else None,
            "source_results_metadata_sha256": _metadata_digest(entries) if include_results else None,
            "snapshot_project": str(clone),
            "snapshot_project_sha256": project_hash,
            "snapshot_results": str(cloned_results) if include_results else None,
            "results_file_count": len(sizes),
            "results_bytes": result_bytes,
            "results_sha256": digest.hexdigest() if include_results else None,
        }
        verify_snapshot_source(provenance)
        rollback.pop_all()
    return clone, provenance
