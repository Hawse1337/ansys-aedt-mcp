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
