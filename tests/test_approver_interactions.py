"""Regression checks for the native approval workspace with isolated requests."""

from __future__ import annotations

import json
from pathlib import Path

from test_approval_workspace import desktop, gui  # noqa: F401


def test_filters_sort_and_clear_do_not_change_requests(desktop):
    app, source = desktop
    pane = app.inbox_view
    other = {
        **source,
        "request_id": "extra",
        "builder_id": "alpha",
        "reason": "补充测量",
        "request_type": "builder_change",
        "platform": "Codex",
    }
    pane.update_rows([source, other])
    pane.sort_by("builder")
    assert pane.tree.get_children() == ("extra", "test-request")
    assert pane.selected_row() == source
    pane.query.set("CODEX 补充")
    assert pane.selected_row() == other
    pane.choice.set("新增 Builder")
    assert pane.selected_row() is None
    assert pane.primary.instate(["disabled"])
    assert pane.secondary.instate(["disabled"])
    assert pane.tree.get_children() == ()
    pane.reset_filters()
    assert pane.tree.get_children() == ("extra", "test-request")
    pane.sort_by("builder")
    assert pane.tree.get_children() == ("test-request", "extra")
    assert pane.selected_row() == other
    assert other["platform"] == "Codex"


def test_expanded_request_survives_refresh_but_closes_when_removed(desktop):
    app, source = desktop
    pane = app.inbox_view
    pane.toggle_reader()
    assert pane._expanded
    app._refresh_pending_requests()
    assert pane._expanded
    assert source["reason"] in pane.details.get("1.0", "end")
    pane.update_rows([{**source, "request_id": "new-version"}])
    assert not pane._expanded
    assert pane.selected_row()["request_id"] == "new-version"
    pane.update_rows([])
    assert pane.selected_row() is None
    assert pane.details.get("1.0", "end-1c") == ""


def test_history_filter_preserves_legacy_decisions(desktop):
    app, request = desktop
    history = app.history_view
    history.update_rows(
        [
            request,
            {**request, "status": "approved", "request_id": "matched", "already_approved": True},
            {**request, "status": "approved", "request_id": "unknown"},
            {**request, "status": "approved", "request_id": "user", "auto_approved": False},
            {**request, "status": "approved", "request_id": "agent", "auto_approved": True},
            {**request, "status": "denied", "request_id": "no"},
            {**request, "status": "expired", "request_id": "expired"},
        ]
    )
    for label, ids in [
        ("未审批", ("test-request", "expired")),
        ("手动通过", ("user",)),
        ("自动通过", ("agent",)),
        ("驳回", ("no",)),
        ("其他通过", ("matched", "unknown")),
    ]:
        history.choice.set(label)
        assert history.tree.get_children() == ids
        assert history.primary.instate(["disabled"])
    history.choice.set("全部状态")
    assert len(history.tree.get_children()) == 7


def test_auto_confirmation_cannot_start_a_scan_in_modal_loop(desktop, monkeypatch):
    app, _ = desktop
    calls = []
    monkeypatch.setattr(gui, "auto_approve_pending", lambda **kw: calls.append(kw) or {})

    def dialog(*args, **kwargs):
        assert kwargs["default"] == gui.messagebox.NO
        app._tick_auto_approval()
        app._save_ui_state()
        assert not json.loads(app.ui_config_path.read_text(encoding="utf-8"))["auto_approve_low_risk"]
        return False

    monkeypatch.setattr(gui.messagebox, "askyesno", dialog)
    app.auto_check.invoke()
    assert calls == []
    assert not app.auto_approval_var.get()


def test_check_new_builder_is_read_only(desktop):
    app, request = desktop
    path = Path(app.inbox_view.selected_row()["request_path"])
    contents = path.read_bytes()
    app._load_request(app.inbox_view.selected_row())
    app.check_candidate()
    assert "首次注册检查" in app.log.get("1.0", "end")
    assert path.read_bytes() == contents
    assert gui.load_allowlist(app.allowlist_path)["builders"] == {}


def test_refresh_preserves_registration_and_switch_clears_old_candidate(desktop):
    app, request = desktop
    app._load_request(app.inbox_view.selected_row())
    other = {"script": request["candidate"], "sha256": request["candidate_sha256"]}
    app.allowlist_path.write_text(json.dumps({"builders": {"other": other}}), encoding="utf-8")
    app.shell.refresh()
    assert app.current_id == app.builder_var.get() == "demo"
    assert app._active_request["request_id"] == request["request_id"]
    assert "等待注册" in app.status_var.get()
    assert app.builder_combo.bind("<MouseWheel>")
    app.builder_var.set("other")
    app.on_select()
    assert app._active_request is None
    assert app._candidate() is None


def test_replacement_during_rejection_does_not_reject_new_request(desktop, monkeypatch):
    app, request = desktop
    row = app.inbox_view.selected_row()
    app._load_request(row)
    path = Path(row["request_path"])
    updated = {**request, "reason": "同一编号下的新版申请"}
    errors = []

    def replace_before_confirm(*args, **kwargs):
        path.write_text(json.dumps(updated), encoding="utf-8")
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", replace_before_confirm)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, text, **kw: errors.append(text))
    app._reject_request(row)
    assert errors and "已更新" in errors[0]
    assert app._active_request is None
    assert app.inbox_view.selected_row()["reason"] == updated["reason"]
    assert json.loads(path.read_text(encoding="utf-8")) == updated


def test_final_review_shows_full_text_and_cancel_never_approves(desktop):
    app, request = desktop
    summaries = []

    def inspect_and_return():
        dialog = app.root.nametowidget(".review_confirmation")
        try:
            summaries.append(dialog.children["summary"].get("1.0", "end"))
        finally:
            dialog.destroy()

    app.root.after(70, inspect_and_return)
    result = gui.confirm_review(
        app.root,
        is_new=True,
        sections=[("申请原因", request["reason"]), ("候选版本", request["candidate_sha256"])],
    )
    assert result is False
    assert request["reason"] in summaries[0]
    assert request["candidate_sha256"] in summaries[0]
    assert gui.load_allowlist(app.allowlist_path)["builders"] == {}
