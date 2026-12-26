"""Exercise submission races and recovery with local campaign files and no broker."""
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import Mock

import pytest
import mcp_server as m
from aedt_guard.daemon import DaemonPaths
from aedt_guard.store import Store


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    root = tmp_path / "camp"
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(tmp_path / "provenance.jsonl"))
    monkeypatch.setattr(m, "_ensure_daemon", lambda *a, **kw: True)
    monkeypatch.setattr(m.worker_client, "execute", Mock(side_effect=AssertionError("no worker expected")))
    _create(root)
    return root


def _create(root, target=-10.0):
    m.spec_create(str(root), "p", "lens", [24., 30.], [
        dict(id="s11", kind="s11", unit="dB", operator="<=", target=target, hard=True, band_ghz=[24., 30.]),
    ])


def _submit(root, **changes):
    return m.submit_guarded_run(str(root), "p", "d", **{"pid": 71, **changes})


def test_duplicate_registration_joins_single_queued_run(campaign):
    with ThreadPoolExecutor(max_workers=3) as executor:
        rows = list(executor.map(_submit, [campaign] * 3))
    assert len({r["run_id"] for r in rows}) == 1
    assert sum(bool(row.get("reused")) for row in rows) == 2
    assert len(DaemonPaths(campaign).list_requests()) == 1
    other = _submit(campaign, pid=72)
    assert other["run_id"] != rows[0]["run_id"]
    assert _submit(campaign, params={"variable": 5})["run_id"] != rows[0]["run_id"]


def test_registration_failure_does_not_fool_retry(campaign, monkeypatch):
    with monkeypatch.context() as scoped:
        scoped.setattr(DaemonPaths, "write_request", Mock(side_effect=OSError("write refused")))
        with pytest.raises(OSError, match="write refused"):
            _submit(campaign)
    status = m.get_run_status(str(campaign))
    assert status["terminal"] and status["reason_code"] == "DISPATCH_FAILED" and not status["executed"]
    assert _submit(campaign)["run_id"] != status["run_id"]


def test_recreated_version_one_does_not_reuse_different_evaluation(campaign):
    run_id = _submit(campaign)["run_id"]
    with Store(campaign / "campaign.sqlite") as store:
        store.set_status(run_id, "COMPLETED")
    assert _submit(campaign)["cached"]
    _create(campaign, target=-20)
    assert _submit(campaign)["run_id"] != run_id


def test_manual_recovery_checks_claim_and_spec_before_opening_worker(campaign):
    run_id = _submit(campaign)["run_id"]
    queue = DaemonPaths(campaign)
    with Store(campaign / "campaign.sqlite") as store:
        store.set_status(run_id, "EXPORTING", notes=json.dumps([{"stage":"EXPORTING"}]))
    assert queue.claim(run_id)
    assert m.resume_guarded_run(str(campaign), run_id, pid=71)["status"] == "BUSY"
    assert not queue.claim(run_id)
    queue.release(run_id)
    _create(campaign, target=-22)
    response = m.resume_guarded_run(str(campaign), run_id, pid=71)
    assert not response["resumed"] and response["reason_code"] == "SPEC_MISMATCH"
    assert queue.claim(run_id)
    m.worker_client.execute.assert_not_called()


@pytest.mark.parametrize("status", ["CREATED", "PREPARED", "SOLVING_EXTRA", "RECOVERY_REQUIRED", "FAILED"])
def test_manual_resume_never_finalizes_an_unconfirmed_run(campaign, status):
    run_id = _submit(campaign)["run_id"]
    with Store(campaign / "campaign.sqlite") as store:
        store.set_status(run_id, status, notes=json.dumps([{"stage":status}]))
    result = m.resume_guarded_run(str(campaign), run_id, pid=71)
    assert result["status"] == status and result["resumed"] is False
    assert DaemonPaths(campaign).claim(run_id)
    m.worker_client.execute.assert_not_called()


def test_manual_resume_restores_original_observation_settings(campaign, monkeypatch):
    run_id = _submit(campaign, sweep_name="s", frequency_ghz=26., frequencies_ghz=[25., 26.],
                     cuts=["theta_phi0"], extra_setups=["aux"])["run_id"]
    with Store(campaign / "campaign.sqlite") as store:
        store.set_status(run_id, "EXPORTING", notes=json.dumps([{"stage":"EXPORTING"}]))
    seen = []
    monkeypatch.setattr(m.CampaignRunner, "resume", lambda self, stage: seen.append(self))
    thread = Mock()
    monkeypatch.setattr(m.threading, "Thread", thread)
    with pytest.raises(ValueError, match="sweep_name"):
        m.resume_guarded_run(str(campaign), run_id, pid=71, sweep_name="other")
    assert m.resume_guarded_run(str(campaign), run_id, pid=71)["status"] == "RUNNING"
    thread.call_args.kwargs["target"]()
    assert len(seen) == 1
    assert seen[0].adapter.extra_setups == ["aux"] and seen[0].adapter.sweep_name == "s"
    assert seen[0].frequency_ghz == 26. and seen[0].frequencies == [25.,26.]
    assert seen[0].cuts == ["theta_phi0"]
    assert DaemonPaths(campaign).claim(run_id)
