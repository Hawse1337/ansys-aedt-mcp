"""Named setup scope with real guard enforcement and an offline HFSS stand-in."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aedt_guard.audit import enforce_analyze, read_audit
from aedt_guard.daemon import DaemonPaths
from aedt_guard.tokens import TokenError, issue_token, verify_token
from aedt_guard.worker_adapter import GuardedAdapter
from aedt_target import AedtTarget
from pyaedt_capabilities import CapabilityError, OfficialCapabilities


@pytest.fixture(autouse=True)
def enforced(tmp_path, monkeypatch):
    monkeypatch.setenv("AEDT_GUARD_ENFORCE", "1")
    monkeypatch.setenv("AEDT_ALLOW_UNGUARDED", "0")
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))


def _issue(root, **kwargs):
    return issue_token(root, run_id="demo", project="P", design="D", setup="S1", **kwargs)


def test_adapter_passes_only_signed_names_through_real_guard(tmp_path, monkeypatch):
    import mcp_server

    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(tmp_path / "runs.jsonl"))
    monkeypatch.setattr(mcp_server, "_ensure_daemon", lambda *a, **kw: True)
    mcp_server.spec_create(str(tmp_path), "P", "metal_lens", [24.0, 30.0], [
        {"id": "s11", "kind": "s11", "unit": "dB", "operator": "<=", "target": -10.0,
         "hard": True, "band_ghz": [24.0, 30.0]},
    ])
    with pytest.raises(ValueError, match="duplicate"):
        mcp_server.submit_guarded_run(str(tmp_path), "P", "D", "S1", pid=71, extra_setups=["S1"])
    assert not (tmp_path / "runs").exists()
    result = mcp_server.submit_guarded_run(str(tmp_path), "P", "D", "S1", pid=71, extra_setups=["S2"])
    [(run_id, request)] = DaemonPaths(tmp_path).list_requests()
    assert run_id == result["run_id"] and request["extra_setups"] == ["S2"]
    app = SimpleNamespace(
        design_type="HFSS", project_name="P", design_name="D",
        get_setups=lambda: ["S1", "S2", "S3"], validate_simple=Mock(return_value=True),
        analyze_setup=Mock(return_value=True),
    )
    desktop = SimpleNamespace(aedt_version_id="2023.1")
    capabilities = OfficialCapabilities(app_resolver=lambda **kw: app)

    def execute(target, command, arguments, **kwargs):
        assert target == AedtTarget("pid", 71) and command == "analyze_design"
        return capabilities._analyze_design(desktop, target, arguments, {})

    adapter = GuardedAdapter(
        pid=71, port=None, project_name="P", design_name="D", setup_name="S1",
        extra_setups=request["extra_setups"], cuts=[], worker_timeout=5, run_token=request["run_token"],
        client=SimpleNamespace(execute=execute),
    )
    assert adapter.submit()["started"]
    assert adapter.analyze_setup("S2")["started"]
    assert not adapter.solve_in_flight
    with pytest.raises(CapabilityError, match="E_UNGUARDED_ANALYZE"):
        adapter.analyze_setup("S3")
    assert [call.kwargs["name"] for call in app.analyze_setup.call_args_list] == ["S1", "S2"]
    assert [(e["setup"], e["allowed"]) for e in read_audit(tmp_path)] == [
        ("S1", True), ("S2", True), ("S3", False),
    ]


def test_single_setup_tokens_keep_old_payload_and_scope(tmp_path):
    path = _issue(tmp_path)
    assert "extra_setups" not in verify_token(path, project="P", design="D", setup="S1")
    result = enforce_analyze("analyze_design", {"run_token": str(path), "extra_setups": ["S2"]},
                             project="P", design="D", setup="S2")
    assert not result["allowed"]


@pytest.mark.parametrize("project,design,setup", [
    ("other", "D", "S2"), ("P", "other", "S2"), ("P", "D", "s2"),
    ("P", "D", None), (None, "D", "S2"), ("P", None, "S2"), ("P", "D", "S"),
])
def test_extra_setups_require_exact_identity(tmp_path, project, design, setup):
    path = _issue(tmp_path, extra_setups=["S2"])
    with pytest.raises(TokenError):
        verify_token(path, project=project, design=design, setup=setup)


@pytest.mark.parametrize("extras", [
    ["S1"], ["S2", "S2"], ["*"], ["?"], [" S2"], ["S2 "], ["s\n2"], [None], [1], [""], "S2", {},
])
def test_bad_scope_refused_before_issuing_token(tmp_path, extras):
    with pytest.raises(TokenError):
        _issue(tmp_path, extra_setups=extras)
    assert not (tmp_path / "runs").exists()


def test_changed_setup_list_is_not_authorised(tmp_path):
    path = _issue(tmp_path, extra_setups=["S2"])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["payload"]["extra_setups"].append("S3")
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(TokenError, match="signature"):
        verify_token(path, project="P", design="D", setup="S3")
