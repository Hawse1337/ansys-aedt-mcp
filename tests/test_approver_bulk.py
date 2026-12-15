"""Bulk operations on isolated approval and optimization records."""

import json
from pathlib import Path

from test_approval_workspace import desktop, gui  # noqa: F401


def _seed_history(app, source):
    pending = Path(app.inbox_view.selected_row()["request_path"])
    archive = pending.parents[1] / "archive"
    archive.mkdir(exist_ok=True)
    for key, status in (("allow", "approved"), ("reject", "denied"), ("past", "expired")):
        row = dict(source, request_id=key, builder_id=key, status=status, auto_approved=False)
        (archive / f"{key}.json").write_text(json.dumps(row), encoding="utf-8")
    app.pages.select(app.history_view)
    app.root.update()
    return pending, archive


def test_history_select_all_confirm_once_skip_pending_and_keep_new_arrivals(desktop, monkeypatch):
    app, source = desktop
    pending, archive = _seed_history(app, source)
    pane = app.history_view
    assert str(app.inbox_view.tree["selectmode"]) == "browse"
    assert pane.tree.bind("<Control-a>") and pane.tree.bind("<Delete>")
    pane.actions.select.invoke()
    app.root.update()
    assert len(pane.tree.selection()) == 4
    assert "(3)" in pane.secondary.cget("text")
    pane.sort_by("builder")
    app._refresh_pending_requests()
    assert len(pane.tree.selection()) == 4
    pane.actions.select.invoke()
    app.root.update()
    assert not pane.tree.selection() and pane.secondary.instate(["disabled"])
    pane.actions.select_all()
    confirm = []

    def prompt(title, text, **opts):
        assert opts["default"] == "no" and "1 条待审批" in text
        confirm.append(text)
        if len(confirm) == 1:
            return False
        # A periodic refresh can run while the native confirmation dialog is open.
        new = dict(source, request_id="later", builder_id="another", status="approved")
        (archive / "later.json").write_text(json.dumps(new), encoding="utf-8")
        app._refresh_pending_requests()
        assert "later" not in pane.tree.selection()
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", prompt)
    pane.secondary.invoke()
    assert len(pane.tree.get_children()) == 4
    pane.secondary.invoke()
    assert len(confirm) == 2
    assert set(pane.tree.get_children()) == {"test-request", "later"}
    assert json.loads(pending.read_text()) == source
    for key in ("allow", "reject", "past"):
        receipt = json.loads((archive / f"{key}.json").read_text())
        assert receipt["history_deleted"] and "reason" not in receipt
    assert gui.load_allowlist(app.allowlist_path)["builders"] == {}


def test_filtered_history_delete_does_not_remove_changed_or_filtered_rows(desktop, monkeypatch):
    app, source = desktop
    _, archive = _seed_history(app, source)
    pane = app.history_view
    pane.actions.select_all()
    pane.choice.set("手动通过")
    assert pane.tree.selection() == ("allow",)
    path = archive / "allow.json"
    changed = json.loads(path.read_text())
    changed["reason"] = "New request"
    path.write_text(json.dumps(changed))
    warnings = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a))
    pane.secondary.invoke()
    assert warnings and json.loads(path.read_text()) == changed
    assert not pane.tree.selection()
    pane.actions.select_all()
    pane.secondary.invoke()
    assert not pane.tree.get_children()
    pane.reset_filters()
    assert set(pane.tree.get_children()) == {"test-request", "reject", "past"}


def test_expanded_review_limits_delete_to_the_displayed_record(desktop, monkeypatch):
    app, source = desktop
    _seed_history(app, source)
    history = app.history_view
    history.actions.select_all()
    history.tree.focus("reject")
    history.toggle_reader()
    assert history.tree.selection() == ("reject",)
    assert history.reader_delete.instate(["!disabled"])
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    history.reader_delete.invoke()
    assert not history._expanded
    assert set(history.tree.get_children()) == {"test-request", "allow", "past"}


def test_run_dialog_removes_only_visible_selection_and_remembers_it(desktop, tmp_path, monkeypatch):
    app, _ = desktop
    log = tmp_path / "events.jsonl"
    monkeypatch.setenv("AEDT_OPTIMIZATION_PROVENANCE", str(log))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    data = "".join(
        json.dumps({"campaign_id": "lens" if i % 2 else "array", "run_id": f"run{i}", "status": "queued"})
        + "\n"
        for i in range(110)
    )
    log.write_text(data, encoding="utf-8")
    dialog = app.show_optimization_runs()
    try:
        assert len(dialog.tree.get_children()) == 110
        dialog.query.set("lens")
        dialog.actions.select_all()
        assert len(dialog.tree.selection()) == 55
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
        dialog.actions.delete.invoke()
        assert len(dialog.rows) == 55
        extra = json.dumps({"campaign_id": "lens", "run_id": "new"}) + "\n"
        with log.open("a", encoding="utf-8") as handle:
            handle.write(extra)
        dialog.refresh()
        assert len(dialog.tree.selection()) == 55 and len(dialog.rows) == 56
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
        dialog.actions.delete.invoke()
        assert [row["run_id"] for row in dialog.rows.values()] == ["new"]
        assert not dialog.tree.selection()
        assert len(app.optimization_rows) == 56
        assert log.read_text(encoding="utf-8") == data + extra
    finally:
        dialog.destroy()
    reopened = app.show_optimization_runs()
    try:
        assert len(reopened.rows) == 56
        reopened.actions.select_all()
        reopened.actions.delete.invoke()
        assert not reopened.rows and not app.optimization_rows
        assert reopened.actions.delete.instate(["disabled"])
        assert reopened.actions.select.instate(["disabled"])
        assert log.read_text(encoding="utf-8") == data + extra
    finally:
        reopened.destroy()
