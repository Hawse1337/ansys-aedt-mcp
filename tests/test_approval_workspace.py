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
    monkeypatch.setattr(gui, "debug_mode_enabled", lambda: False)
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


def test_debug_mode_requires_confirmation_and_reflects_failed_writes(desktop, monkeypatch):
    app, _ = desktop
    saved = False
    writes = []
    confirmations = []
    errors = []

    def save_mode(enabled):
        nonlocal saved
        saved = enabled
        writes.append(enabled)

    def ask(title, message, **options):
        confirmations.append((title, message, options))
        return len(confirmations) > 1

    assert app.root.title() == "AEDT Builder Approver"
    assert not app.debug_mode_var.get()
    monkeypatch.setattr(gui, "debug_mode_enabled", lambda: saved)
    monkeypatch.setattr(gui, "set_debug_mode", save_mode)
    monkeypatch.setattr(gui.messagebox, "askyesno", ask)

    app.debug_check.invoke()
    assert not app.debug_mode_var.get() and not writes
    _, message, options = confirmations[0]
    assert "ansys-aedt-debug" in message and "正在运行的已批准仿真" in message
    assert options == {"icon": gui.messagebox.WARNING, "default": gui.messagebox.NO, "parent": app.root}

    app.debug_check.invoke()
    assert app.debug_mode_var.get() and writes == [True]

    def unwritable(_enabled):
        raise PermissionError("cannot save preference")

    monkeypatch.setattr(gui, "set_debug_mode", unwritable)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kw: errors.append(args))
    app.debug_check.invoke()
    assert app.debug_mode_var.get() and errors == [("调试模式设置失败", "cannot save preference")]

    monkeypatch.setattr(gui, "set_debug_mode", save_mode)
    app.debug_check.invoke()
    assert not app.debug_mode_var.get() and writes == [True, False]
    assert len(confirmations) == 2 and not app.auto_approval_var.get()


def test_auto_diagnostics_match_the_current_request_and_refresh_both_views(desktop, monkeypatch):
    app, request = desktop
    inbox, history = app.inbox_view, app.history_view
    path = Path(inbox.selected_row()["request_path"])
    other = {**request, "request_id": "other-request", "builder_id": "another-builder"}
    path.with_name("other-request.json").write_text(json.dumps(other), encoding="utf-8")
    app._refresh_pending_requests()
    app.auto_approval_var.set(True)
    app._refresh_pending_requests()
    assert "等待下一轮检查" in inbox.details.get("1.0", "end")

    submitted = inbox.rows[request["request_id"]]
    skipped = {k: submitted[k] for k in ("request_id", "_mtime", "candidate_sha256")}
    skipped["reasons"] = ["new imports: socket", "diff too large: 324 changed lines"]
    report = {"skipped": [skipped], "approved": []}
    monkeypatch.setattr(gui, "auto_approve_pending", lambda **kwargs: report)
    app._tick_auto_approval()
    shown = inbox.details.get("1.0", "end")
    assert shown.index("未自动通过的原因") < shown.index("申请原因")
    assert "新的模块：socket" in shown and "增删 324 行" in shown
    assert request["reason"] in shown and inbox.selected_row() == submitted
    assert "reasons" not in json.loads(path.read_text(encoding="utf-8"))
    app.pages.select(history)
    app.root.update()
    history.tree.selection_set(request["request_id"])
    app.root.update()
    assert "新的模块：socket" in history.details.get("1.0", "end")
    history.tree.selection_set(other["request_id"])
    app.root.update()
    assert "socket" not in history.details.get("1.0", "end")
    assert "等待下一轮检查" in history.details.get("1.0", "end")

    # An older scan (including one racing a same-ID replacement) may not
    # annotate the replacement. A later empty scan clears previous diagnostics.
    history.tree.selection_set(request["request_id"])
    changed = {**request, "candidate_sha256": "0" * 64}
    path.write_text(json.dumps(changed), encoding="utf-8")
    app._tick_auto_approval()
    assert "等待下一轮检查" in history.details.get("1.0", "end")
    assert "socket" not in history.details.get("1.0", "end")
    skipped.update({k: history.selected_row()[k] for k in ("_mtime", "candidate_sha256")})
    skipped["reasons"] = ["首次注册的输出目录尚未获准。"]
    app._tick_auto_approval()
    assert skipped["reasons"][0] in history.details.get("1.0", "end")
    app.auto_check.invoke()
    assert "上次未自动通过的原因（自动审批已关闭）" in history.details.get("1.0", "end")
    report["skipped"] = []
    app.auto_approval_var.set(True)
    app._tick_auto_approval()
    assert skipped["reasons"][0] not in history.details.get("1.0", "end")


def test_global_scan_failure_is_reported_once_and_recovers(desktop, monkeypatch):
    app, _ = desktop
    app.auto_approval_var.set(True)
    def unavailable(**kwargs):
        raise ValueError("cannot read allowlist: fixture.json")
    monkeypatch.setattr(gui, "auto_approve_pending", unavailable)
    app._tick_auto_approval()
    app._tick_auto_approval()
    assert "本轮自动检查未完成\n无法读取批准清单：fixture.json" in app.inbox_view.details.get("1.0", "end")
    assert app.log.get("1.0", "end").count("无法读取批准清单：fixture.json") == 1
    monkeypatch.setattr(gui, "auto_approve_pending", lambda **kwargs: {"approved": [], "skipped": []})
    app._tick_auto_approval()
    assert "本轮自动检查未完成" not in app.inbox_view.details.get("1.0", "end")
