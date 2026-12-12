"""Per-user permission and file scope for the separate AEDT debug endpoint."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any


_ENABLED = b"enabled\n"
_PATH_ARGUMENTS = frozenset({
    "project_path", "path", "save_as", "output", "output_path", "output_dir", "acf_file", "points_file",
})


def _profile_dir() -> Path:
    local_appdata = os.environ.get("LOCALAPPDATA")
    base = Path(local_appdata) if local_appdata else Path.home() / ".local" / "state"
    return base / "ansys-aedt-mcp"


def debug_workspace() -> Path:
    path = _profile_dir().resolve() / "debug-workspace"
    if path.resolve() != path:
        raise OSError(f"The AEDT debug workspace must be a local directory, not a link: {path}")
    return path


def debug_mode_enabled() -> bool:
    try:
        return (_profile_dir() / "debug-mode").read_bytes() == _ENABLED
    except OSError:
        return False


def set_debug_mode(enabled: bool) -> None:
    """Update the desktop user's opt-in without touching live MCP processes."""
    path = _profile_dir() / "debug-mode"
    if not enabled:
        path.unlink(missing_ok=True)
        return

    debug_workspace().mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(dir=path.parent, prefix="debug-mode.")
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(_ENABLED)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _workspace_path(value: Any, root: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a file or directory path in the AEDT debug workspace.")
    try:
        resolved = (root / Path(value).expanduser()).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Cannot resolve the AEDT debug path.") from exc
    if not resolved.is_relative_to(root):
        raise ValueError(f"AEDT debug files must stay inside {root}. Use a copy of your project there.")
    return str(resolved)


def constrain_debug_paths(arguments: dict[str, Any]) -> dict[str, Any]:
    """Resolve debug paths before forwarding to a broker or artifact tool."""
    root = debug_workspace().resolve()
    scoped = dict(arguments)
    for name in _PATH_ARGUMENTS & arguments.keys():
        value = arguments[name]
        if value is not None and value != "":
            scoped[name] = _workspace_path(value, root)
    for name in ("project", "project_name"):
        value = arguments.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if value.lower().endswith((".aedt", ".aedb")) or any(c in value for c in "/\\:"):
            scoped[name] = _workspace_path(value, root)
        else:
            # A bare project name can be resolved to a file by the PyAEDT project guard.
            for extension in (".aedt", ".aedb"):
                _workspace_path(value + extension, root)
    if "paths" in arguments:
        values = arguments["paths"]
        if not isinstance(values, list):
            raise ValueError("Expected a list of paths in the AEDT debug workspace.")
        scoped["paths"] = [_workspace_path(value, root) for value in values]
    return scoped
