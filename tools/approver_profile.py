"""Resolve the desktop operator's guard when the EXE is opened without arguments."""

from __future__ import annotations

import json
import os
from pathlib import Path


DEFAULT_GUARD = Path(r"C:\ProgramData\ansys-aedt-mcp")


def desktop_paths(allowlist: str | None, approved_dir: str | None) -> tuple[Path, Path]:
    explicit_state = os.environ.get("AEDT_MCP_STATE_DIR") or os.environ.get("AEDT_APPROVAL_REQUESTS_DIR")
    local = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home())
    profile_path = local / "ansys-aedt-mcp" / "approver-profile.json"
    if allowlist or approved_dir or explicit_state or not profile_path.is_file():
        return Path(allowlist or DEFAULT_GUARD / "builders.local.json"), Path(approved_dir or DEFAULT_GUARD / "approved")

    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        registry = Path(profile["allowlist"])
        state = Path(profile["state_dir"])
        approved = Path(profile.get("approved_dir", registry.parent / "approved"))
        if not all(path.is_absolute() for path in (registry, state, approved)):
            raise ValueError("请使用绝对路径")
        if not registry.is_file() or not state.is_dir():
            raise ValueError("找不到配置中的白名单文件或守卫状态目录")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError(f"无法读取桌面审批配置 {profile_path}\n{exc}") from exc

    os.environ["AEDT_MCP_STATE_DIR"] = str(state)
    os.environ.setdefault("AEDT_APPROVER_UI_CONFIG", str(state / "builder_approver_ui.json"))
    return registry, approved
