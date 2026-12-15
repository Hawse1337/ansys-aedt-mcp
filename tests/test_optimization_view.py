# -*- coding: utf-8 -*-
"""Tests for the GUI-side optimisation provenance reader."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

import optimization_view  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_runs(tmp_path, monkeypatch):
    source = tmp_path / "runs.jsonl"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(source))
    return source


def test_reads_provenance_and_gate(tmp_path: Path, monkeypatch):
    provenance = tmp_path / "runs.jsonl"
    provenance.write_text(
        json.dumps(
            {
                "source": "aster",
                "optimizer": "aster",
                "campaign_id": "c1",
                "campaign_dir": str(tmp_path / "campaign"),
                "status": "completed",
            }
        )
        + "\n"
        + json.dumps({"source": "manual", "status": "completed"})
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(provenance))
    rows = optimization_view.read_recent(10)
    assert [row["source"] for row in rows] == ["manual", "aster"]
    assert optimization_view.is_optimizer_run(rows[1]) is True
    assert optimization_view.is_optimizer_run(rows[0]) is False

    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "optimization_gate.json").write_text(
        json.dumps({"passed": True, "missing": []}), encoding="utf-8"
    )
    assert optimization_view.gate_for_campaign(str(campaign))["passed"] is True
    assert optimization_view.gate_for_campaign(str(tmp_path / "missing"))["passed"] is False


def _campaign(path, status):
    payload = {
        "campaign_id": "c1", "status": status, "optimizer": "aster", "source": "aster",
        "runs": [{"status": "COMPLETED"}, {"status": "APPROVAL_REQUIRED"},
                 {"status": "PREFLIGHT_BLOCKED"}],
        "pareto": [{"candidate_id": "a"}], "acceptance": {"passed": True},
    }
    (path / optimization_view.MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")
    return payload


@pytest.mark.parametrize("old_pass", [True, False, None])
@pytest.mark.parametrize("status,label", [
    ("waiting_for_approval", "等待审批"), ("waiting_for_preflight", "预检受阻"),
])
def test_current_pause_overrides_gate_and_feasible_history(tmp_path, old_pass, status, label):
    _campaign(tmp_path, status)
    if old_pass is not None:
        (tmp_path / optimization_view.GATE_NAME).write_text(json.dumps({"passed": old_pass}), encoding="utf-8")
    gate = optimization_view.gate_for_campaign(str(tmp_path), campaign_id="c1")
    assert gate["passed"] is False
    assert "no_pending_submission" in gate["missing"]
    assert optimization_view.gate_label(gate) == label


def test_resumed_and_reused_directories_do_not_inherit_the_wrong_status(tmp_path):
    path = str(tmp_path)
    gate_path = tmp_path / optimization_view.GATE_NAME
    gate_path.write_text('{"passed":true, "campaign_id":"c1"}', encoding="utf-8")
    manifest = _campaign(tmp_path, "waiting_for_preflight")
    manifest["pending_candidate_id"] = "retry"
    (tmp_path / optimization_view.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    assert optimization_view.gate_label(optimization_view.gate_for_campaign(path)) == "运行中"
    for status in ("running", "failed"):
        _campaign(tmp_path, status)
        assert optimization_view.gate_for_campaign(path)["passed"] is False
    _campaign(tmp_path, "completed")
    assert optimization_view.gate_label(optimization_view.gate_for_campaign(path)) == "PASS"
    assert optimization_view.gate_for_campaign(path, campaign_id="old")["passed"] is False
    gate_path.write_text('{"passed":true,"campaign_id":"old"}', encoding="utf-8")
    assert optimization_view.gate_for_campaign(path)["passed"] is False
    gate_path.unlink()
    assert optimization_view.gate_for_campaign(path)["passed"] is True


@pytest.mark.parametrize("name,bad_data", [
    (optimization_view.MANIFEST_NAME, "[]"),
    (optimization_view.MANIFEST_NAME, "{"),
    (optimization_view.GATE_NAME, '{"passed":"false"}'),
    (optimization_view.GATE_NAME, "{"),
])
def test_bad_files_do_not_turn_into_passes(tmp_path, name, bad_data):
    _campaign(tmp_path, "completed")
    (tmp_path / optimization_view.GATE_NAME).write_text('{"passed":true}', encoding="utf-8")
    (tmp_path / name).write_text(bad_data, encoding="utf-8")
    assert optimization_view.gate_for_campaign(str(tmp_path))["passed"] is False


def test_runs_dialog_filters_current_gate_and_keeps_recorded_event(tmp_path, isolated_runs):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from optimization_dialog import RunsDialog

    _campaign(tmp_path, "waiting_for_preflight")
    items = [{"source": "aster", "campaign_dir": str(tmp_path), "campaign_id": cid,
              "status": "refused"} for cid in ("c1", "old")]
    content = "\n".join(map(json.dumps, items))
    isolated_runs.write_text(content, encoding="utf-8")
    dialog = SimpleNamespace(tree=Mock(), gates={}, query=Mock(), empty=Mock(), sync=Mock(), on_refresh=Mock())
    dialog.tree.selection.return_value = dialog.tree.get_children.return_value = ()
    dialog.query.get.return_value = "预检受阻"
    dialog.render = lambda: RunsDialog.render(dialog)
    RunsDialog.refresh(dialog)
    assert [r["campaign_id"] for r in dialog.rows.values()] == ["c1"]
    assert dialog.tree.insert.call_args.kwargs["values"][-2:] == ("refused", "预检受阻")
    _campaign(tmp_path, "completed")
    dialog.query.get.return_value = "pass"
    RunsDialog.refresh(dialog)
    assert [r["campaign_id"] for r in dialog.rows.values()] == ["c1"]
    assert dialog.tree.insert.call_args.kwargs["values"][-2:] == ("refused", "PASS")
    assert isolated_runs.read_text(encoding="utf-8") == content


def test_remove_selected_events_is_local_to_account_and_source(isolated_runs, tmp_path, monkeypatch):
    gate = tmp_path / "optimization_gate.json"
    gate.write_bytes(b'{"passed":true}')
    original = b'{"status":"queued"}\r\n{"status":"running"}\r\n{"status":"completed"}\r\n'
    isolated_runs.write_bytes(original)
    rows = optimization_view.read_recent(None)
    assert optimization_view.remove_runs([rows[0], rows[2]]) == 2
    assert optimization_view.read_recent(1) == [rows[1]]
    assert optimization_view.remove_runs([rows[1]]) == 1
    assert optimization_view.read_recent(None) == []
    assert isolated_runs.read_bytes() == original
    assert gate.read_bytes() == b'{"passed":true}'
    with monkeypatch.context() as account:
        account.setenv("LOCALAPPDATA", str(tmp_path / "other-user"))
        assert len(optimization_view.read_recent()) == 3
    with monkeypatch.context() as different_source:
        other = tmp_path / "other.jsonl"
        other.write_bytes(original)
        different_source.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(other))
        assert len(optimization_view.read_recent()) == 3
        with pytest.raises(ValueError, match="已变更"):
            optimization_view.remove_runs(rows)
    assert optimization_view.read_recent() == []


def test_appended_duplicates_and_refresh_keep_distinct_ids(isolated_runs):
    line = b'{"run_id":"same","status":"failed"}\n'
    isolated_runs.write_bytes(line * 2)
    newest, oldest = optimization_view.read_recent()
    assert newest["_view_id"] != oldest["_view_id"]
    with isolated_runs.open("ab") as stream:
        stream.write(line)
    assert optimization_view.remove_runs([newest]) == 1
    appended, previous = optimization_view.read_recent()
    assert previous == oldest and appended != newest
    assert optimization_view.remove_runs([oldest]) == 1
    assert optimization_view.read_recent() == [appended]
    with pytest.raises(ValueError, match="已变更"):
        optimization_view.remove_runs([newest])
    assert isolated_runs.read_bytes() == line * 3


def test_remove_rejects_stale_snapshot_before_hiding_anything(isolated_runs):
    isolated_runs.write_bytes(b'{"run_id":"A"}\n{"run_id":"B"}\n')
    selected = optimization_view.read_recent()
    isolated_runs.write_bytes(b'{"run_id":"C"}\n{"run_id":"B"}\n')
    with pytest.raises(ValueError, match="已变更"):
        optimization_view.remove_runs(selected)
    current = optimization_view.read_recent()
    assert [row["run_id"] for row in current] == ["B", "C"]
    with pytest.raises(ValueError, match="已变更"):
        optimization_view.remove_runs([{**current[0], "run_id": "changed"}])
    assert optimization_view.read_recent() == current


def test_read_through_chunk_boundary_and_limit_visible_rows(isolated_runs):
    lines = [json.dumps({"run_id": i, "value": "a" * 390}) for i in range(220)]
    isolated_runs.write_bytes(("\r\n".join(lines) + "\r\n{partial").encode())
    rows = optimization_view.read_recent(None)
    assert [r["run_id"] for r in rows] == list(reversed(range(220)))
    assert optimization_view.read_recent() == rows[:200]
    assert optimization_view.remove_runs(rows[:213]) == 213
    assert optimization_view.read_recent(3) == rows[213:216]
    assert optimization_view.remove_runs([]) == 0


def test_bad_index_is_never_overwritten(isolated_runs):
    isolated_runs.write_bytes(b'{"run_id":"A"}\n{"run_id":"B"}\n')
    rows = optimization_view.read_recent()
    index = optimization_view._index_path(isolated_runs.resolve())
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b"{broken")
    with pytest.raises(ValueError, match="索引"):
        optimization_view.remove_runs(rows)
    assert index.read_bytes() == b"{broken"
