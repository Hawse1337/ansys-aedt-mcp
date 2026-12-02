"""Exercise the desktop queue and its destructive action confirmations with isolated data."""
import json
import sys
from pathlib import Path

import pytest

tk = pytest.importorskip("tkinter")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import builder_approver_gui as gui


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    requests = tmp_path / "requests"
    monkeypatch.setenv("AEDT_APPROVAL_REQUESTS_DIR", str(requests))
    monkeypatch.setenv("AEDT_APPROVER_UI_CONFIG", str(tmp_path / "ui.json"))
    monkeypatch.setenv("AEDT_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(gui.ApprovalWatcher, "start", lambda self: None)
    allowlist = tmp_path / "builders.json"
    allowlist.write_text('{"builders":{}}', encoding="utf-8")
    candidate = tmp_path / "demo.py"
    candidate.write_text("def run():\n    return 1\n", encoding="utf-8")
    request = dict(request_id="test-request", builder_id="demo", status="pending",
                   request_type="new_builder", requested_at="2026-10-01T10:00:00+08:00",
                   candidate=str(candidate), candidate_sha256=gui.sha256(candidate),
                   reason=("这段文字应当可以完整换行显示。" * 80) + "\n最后一行")
    (requests / "pending").mkdir(parents=True)
    (requests / "pending" / "test-request.json").write_text(json.dumps(request), encoding="utf-8")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip("Tk display unavailable: %s" % exc)
    root.withdraw()
    app = gui.ApproverApp(root, allowlist, tmp_path / "approved")
    root.update()
    yield app, request
    app._on_close()


def test_review_stale_rejection_and_history_deletion(desktop, monkeypatch):
    app, request = desktop
    inbox, history = app.inbox_view, app.history_view
    assert request["reason"] in inbox.details.get("1.0", "end-1c")
    app.pages.select(history)
    app.root.update()
    assert history.selected_row()["request_id"] == request["request_id"]
    assert history.secondary.instate(["disabled"])
    row = inbox.selected_row()
    app._load_request(row)
    assert app.pages.select() == str(app.editor)
    assert request["reason"] in app.request_info_var.get()
    app.pages.select(inbox)
    app.root.update()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    inbox.secondary.invoke()
    assert inbox.tree.exists(request["request_id"])
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    inbox.secondary.invoke()
    assert not inbox.tree.exists(request["request_id"])
    assert app._active_request is None
    assert app._reviewed_request_id == request["request_id"]
    app.pages.select(history)
    app.root.update()
    assert history.tree.item(request["request_id"], "text") == "驳回"
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    history.secondary.invoke()
    assert history.tree.exists(request["request_id"])
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    history.secondary.invoke()
    assert not history.tree.exists(request["request_id"])


def test_checkbox_confirmation_and_selection_survive_refresh(desktop, monkeypatch):
    app, request = desktop
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    app.auto_check.invoke()
    assert not app.auto_approval_var.get()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    app.auto_check.invoke()
    assert app.auto_approval_var.get() and app.auto_check.instate(["selected"])
    assert "Approver.indicator" in str(gui.ttk.Style(app.root).layout("TCheckbutton"))
    inbox = app.inbox_view
    inbox.tree.column("reason", width=600)
    app._refresh_pending_requests()
    assert inbox.tree.column("reason", "width") == 600
    assert inbox.selected_row()["request_id"] == request["request_id"]
    assert inbox.tree.cget("xscrollcommand") and inbox.tree.cget("yscrollcommand")
    assert str(inbox.split.cget("orient")) == "vertical"
