import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from approver_profile import DEFAULT_GUARD, desktop_paths


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    for name in ("AEDT_MCP_STATE_DIR", "AEDT_APPROVAL_REQUESTS_DIR", "AEDT_APPROVER_UI_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    registry = tmp_path / "project" / "builders.local.json"
    registry.parent.mkdir()
    registry.write_text('{"builders": {}}', encoding="utf-8")
    state = tmp_path / "project-state"
    state.mkdir()
    config = tmp_path / "ansys-aedt-mcp" / "approver-profile.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"allowlist": str(registry), "state_dir": str(state)}), encoding="utf-8")
    return registry, state, config


def test_double_click_resolves_registry_inbox_and_ui_settings_together(profile):
    registry, state, _ = profile
    assert desktop_paths(None, None) == (registry, registry.parent / "approved")
    assert Path(os.environ["AEDT_MCP_STATE_DIR"]) == state
    assert Path(os.environ["AEDT_APPROVER_UI_CONFIG"]) == state / "builder_approver_ui.json"


def test_explicit_launch_ignores_desktop_profile(profile, monkeypatch):
    registry, state, _ = profile
    assert desktop_paths(str(registry), str(state)) == (registry, state)
    assert "AEDT_MCP_STATE_DIR" not in os.environ
    monkeypatch.setenv("AEDT_APPROVAL_REQUESTS_DIR", str(state))
    assert desktop_paths(None, None)[0] == DEFAULT_GUARD / "builders.local.json"


def test_stale_profile_reports_error_before_opening_any_queue(profile):
    registry, _, _ = profile
    registry.unlink()
    with pytest.raises(ValueError, match="approver-profile.json"):
        desktop_paths(None, None)
    assert "AEDT_MCP_STATE_DIR" not in os.environ
