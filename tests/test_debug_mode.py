from pathlib import Path

import pytest

from aedt_debug_mode import constrain_debug_paths, debug_mode_enabled, debug_workspace, set_debug_mode


def test_debug_mode_is_opt_in_per_account(tmp_path, monkeypatch):
    first = tmp_path / "account-a"
    second = tmp_path / "account-b"
    monkeypatch.setenv("LOCALAPPDATA", str(first))
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "production"))
    assert not debug_mode_enabled()

    set_debug_mode(True)
    assert debug_mode_enabled()
    assert debug_workspace().is_dir()
    monkeypatch.setenv("LOCALAPPDATA", str(second))
    assert not debug_mode_enabled()
    monkeypatch.setenv("LOCALAPPDATA", str(first))
    assert debug_mode_enabled()

    set_debug_mode(False)
    assert not debug_mode_enabled()
    assert not (tmp_path / "production").exists()


def test_debug_paths_are_resolved_inside_the_debug_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    set_debug_mode(True)
    root = debug_workspace()
    arguments = {"project_name": "Copy", "save_as": "new/Copy.aedt", "paths": ["results.csv"]}
    resolved = constrain_debug_paths(arguments)
    assert resolved["project_name"] == "Copy"
    assert Path(resolved["save_as"]) == root / "new" / "Copy.aedt"
    assert Path(resolved["paths"][0]) == root / "results.csv"
    assert arguments["save_as"] == "new/Copy.aedt"

    for field, value in [
        ("project_name", str(tmp_path / "live.aedt")),
        ("output_dir", "../live-results"),
        ("paths", [str(tmp_path / "live.csv")]),
    ]:
        with pytest.raises(ValueError, match="must stay inside"):
            constrain_debug_paths({field: value})


def test_debug_paths_refuse_a_bare_project_name_linking_outside(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    set_debug_mode(True)
    try:
        (debug_workspace() / "Alias.aedt").symlink_to(tmp_path / "live.aedt")
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    with pytest.raises(ValueError, match="must stay inside"):
        constrain_debug_paths({"project_name": "Alias"})
