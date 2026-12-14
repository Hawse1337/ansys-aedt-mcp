# -*- coding: utf-8 -*-
"""AEDT Builder Approver — operator GUI for approved builders.

Double-click the built .exe (or run this file) to:
  * compare a candidate builder with the currently approved copy;
  * see the request's platform/session metadata (sidecar next to the candidate);
  * approve the candidate and update the allowlist atomically;
  * edit the parameter schema (e.g. add a new enum value).

Operator-only tool; it does not execute model code.
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import getpass
import hashlib
import json
import os
import sys
import tempfile
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from aedt_debug_mode import debug_mode_enabled, set_debug_mode
from approval_inbox import decide_request, delete_history, list_history
from approval_inbox import list_pending as list_pending_requests
from approval_inbox import pending_dir as approval_pending_dir
from approval_inbox import reconcile_requests as reconcile_approval_requests
from approval_apply import apply_request, commit_entry, commit_manual_entry, merge_schema, stage_script
from approval_watch import ApprovalWatcher
from approver_version import VERSION
from approver_profile import DEFAULT_GUARD as GUARD_DIR, desktop_paths
from approval_workspace import RequestPane, describe_auto_reason
from approver_theme import ACCENT, BG, CARD, FONT, LINE, NAVY, TEXT, apply_modern_style
from approver_shell import Shell, confirm_review
from auto_approval import auto_approve_pending
from notify import windows_toast
from optimization_view import gate_for_campaign, is_optimizer_run, read_recent
from schema_editor import SchemaEditorDialog


def asset_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "assets" / name


def ui_config_path() -> Path:
    override = os.environ.get("AEDT_APPROVER_UI_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "ansys-aedt-mcp" / "builder_approver_ui.json"


def load_ui_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - missing/corrupt UI state is harmless
        return {}


def save_ui_config(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(prefix="approver-ui-", suffix=".json", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - UI convenience must never block approval
        pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_allowlist(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_builder(entry: dict) -> tuple[bool, str, str, str]:
    script = Path(entry.get("script", ""))
    expected = str(entry.get("sha256", "")).lower()
    if not script.is_file():
        return False, str(script), expected, "(missing)"
    actual = sha256(script)
    return actual == expected, str(script), expected, actual


def _candidate_sidecars(candidate: Path) -> list[Path]:
    return [
        candidate.with_name(candidate.stem + ".approval-request.json"),
        candidate.with_name(candidate.name + ".approval-request.json"),
        GUARD_DIR / "approval_requests" / (candidate.stem + ".json"),
        candidate.parent / "approval-request.json",
    ]


def load_request_metadata(candidate: Path) -> tuple[dict | None, Path | None, bool]:
    """Return (metadata, sidecar_path, stale_hash)."""
    if not candidate.is_file():
        return None, None, False
    digest = sha256(candidate)
    for path in _candidate_sidecars(candidate):
        if not path.is_file():
            continue
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(meta, dict):
            continue
        expected = str(meta.get("candidate_sha256", "")).lower()
        stale = bool(expected and expected != digest)
        return meta, path, stale
    return None, None, False


def format_source(meta: dict | None) -> str:
    if not meta:
        return "未提供来源（可点“编辑来源信息”补充）"
    platform = str(meta.get("platform") or "未知平台")
    session_id = str(meta.get("session_id") or "")
    title = str(meta.get("session_title") or "")
    parts = [platform]
    if session_id:
        parts.append("会话 " + session_id)
    if title:
        parts.append(title)
    return " / ".join(parts)


def request_time(meta: dict | None, candidate: Path) -> str:
    if meta and meta.get("requested_at"):
        return str(meta["requested_at"])
    return datetime.datetime.fromtimestamp(candidate.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


class ApproverApp:
    def __init__(self, root: tk.Tk, allowlist_path: Path, approved_dir: Path) -> None:
        self.root = root
        self.allowlist_path = allowlist_path
        self.approved_dir = approved_dir
        self.data: dict = {}
        self.current_id: str | None = None
        self.request_meta: dict | None = None
        self.request_meta_path: Path | None = None
        self.request_meta_stale = False
        self.ui_config_path = ui_config_path()
        self.ui_config = load_ui_config(self.ui_config_path)
        self.notifications_var = tk.BooleanVar(value=bool(self.ui_config.get("notifications", True)))
        self.auto_approval_var = tk.BooleanVar(
            value=bool(self.ui_config.get("auto_approve_low_risk", False))
        )
        self.auto_approval_status_var = tk.StringVar(value="")
        self.debug_mode_var = tk.BooleanVar(value=debug_mode_enabled())
        self._auto_skips: dict[tuple, tuple[str, ...]] = {}
        self._auto_scan_error = ""
        self._watch_candidate = ""
        self.pending_requests: list[dict] = []
        self._active_request: dict | None = None
        self._pending_refresh_after = None
        self.optimization_rows: list[dict] = []
        self.watcher: ApprovalWatcher | None = None
        self._reviewed_request_id: str | None = None

        root.title("AEDT Builder Approver")
        width = min(1360, max(640, root.winfo_screenwidth() - 65))
        height = min(900, max(480, root.winfo_screenheight() - 110))
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, 740), min(height, 500))
        root.configure(bg=BG)
        apply_modern_style(root)
        self.shell = Shell(self, asset_path)
        self.pages = ttk.Notebook(self.shell.body)
        self.pages.pack(fill="both", expand=True, padx=20, pady=(0, 18))
        pane_options = dict(refresh=self._refresh_pending_requests, review=self._load_request,
                            reject=self._reject_request, remove=self._delete_history,
                            auto_check=self._auto_diagnostic)
        self.inbox_view = RequestPane(self.pages, history=False, **pane_options)
        self.history_view = RequestPane(self.pages, history=True, **pane_options)
        self.editor = ttk.Frame(self.pages, padding=14, style="Card.TFrame")
        self.pages.add(self.inbox_view, text="待审批")
        self.pages.add(self.history_view, text="审批历史")
        self.pages.add(self.editor, text="Builder 审查")
        self._build_editor()
        self.shell.select()
        self.pages.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.refresh()
        self._restore_ui_state()
        self._update_auto_approval_status()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.watcher = ApprovalWatcher(
            lambda: self.allowlist_path,
            lambda: self.current_id,
            lambda: self._watch_candidate,
            lambda: bool(self.notifications_var.get()),
            self._notify_from_watcher,
            lambda text: self.root.after(0, lambda: self._log(text)),
            requests_getter=approval_pending_dir,
        )
        self.watcher.start()
        self._refresh_pending_requests()
        self.root.after(300, self._tick_optimization)
        self.root.after(1500, self._tick_auto_approval)

    def _build_editor(self) -> None:
        actions = ttk.Frame(self.editor, padding=(4, 12, 4, 2))
        actions.pack(side="bottom", fill="x")
        tk.Frame(self.editor, bg=LINE, height=1).pack(side="bottom", fill="x", pady=(8,0))
        ttk.Button(actions, text="返回待审批", command=lambda: self.shell.navigate(0)).pack(side="left")
        ttk.Button(actions, text="批准并更新清单", command=self.apply_approval,
                   style="Accent.TButton").pack(side="right")
        ttk.Button(actions, text="检查候选版本", command=self.check_candidate,
                   style="Secondary.TButton").pack(side="right", padx=8)
        split = tk.PanedWindow(self.editor, orient="horizontal", sashwidth=5, bg=LINE,
                               relief="flat", bd=0, opaqueresize=True)
        split.pack(fill="both", expand=True)
        left = ttk.Frame(split)
        split.add(left, minsize=285, stretch="always")
        canvas = tk.Canvas(left, width=385, height=400, bg=CARD, bd=0, highlightthickness=0)
        bar = ttk.Scrollbar(left, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        form = ttk.Frame(canvas, padding=(8, 6, 12, 10))
        item = canvas.create_window(0, 0, window=form, anchor="nw")
        form.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))
        def section(title):
            ttk.Label(form, text=title, foreground=ACCENT, font=(FONT, 12, "bold")).pack(
                anchor="w", pady=(12, 6))
        def path_row(variable, command):
            row = ttk.Frame(form)
            row.pack(fill="x")
            field = ttk.Entry(row, textvariable=variable)
            field.pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="浏览…", command=command).pack(side="right", padx=(5, 0))
            return field

        section("批准清单")
        self.allowlist_var = tk.StringVar(value=str(self.allowlist_path))
        path_row(self.allowlist_var, self.browse_allowlist).bind("<Return>", lambda _: self.refresh())
        row = ttk.Frame(form)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="刷新清单", command=self.refresh).pack(side="left")
        ttk.Button(row, text="打开目录", command=self.open_allowlist_dir).pack(side="left", padx=5)
        section("已批准的 Builder")
        row = ttk.Frame(form)
        row.pack(fill="x")
        self.builder_var = tk.StringVar()
        self.builder_combo = ttk.Combobox(row, textvariable=self.builder_var, state="readonly")
        self.builder_combo.pack(side="left", fill="x", expand=True)
        self.builder_combo.bind("<<ComboboxSelected>>", lambda _: self.on_select())
        ttk.Button(row, text="检查状态", command=self.check_current).pack(side="right", padx=(5, 0))
        self.status_var = tk.StringVar()
        self.status_label = ttk.Label(form, textvariable=self.status_var, style="Muted.TLabel", wraplength=380)
        self.status_label.pack(anchor="w", pady=4)
        self.detail = scrolledtext.ScrolledText(form, height=4, width=1, wrap="char", state="disabled",
                                                fg=TEXT, bg="#f3f8f6", relief="flat", font=("Consolas", 9),
                                                padx=8, pady=5)
        self.detail.pack(fill="x")
        row = ttk.Frame(form)
        row.pack(fill="x", pady=5)
        ttk.Button(row, text="编辑参数", command=self.edit_schema).pack(side="left")
        ttk.Button(row, text="打开批准目录", command=self.open_approved_dir).pack(side="left", padx=5)
        section("候选文件")
        self.candidate_var = tk.StringVar()
        self.candidate_entry = path_row(self.candidate_var, self.browse_candidate)
        self.candidate_entry.bind("<FocusOut>", lambda _: self._save_ui_state())
        self.candidate_var.trace_add("write", lambda *_: self._update_candidate_status())
        self.full_path_var = tk.StringVar()
        self.candidate_status_var = tk.StringVar(value="请选择候选文件。")
        self.request_info_var = tk.StringVar()
        info = []
        for variable in (self.candidate_status_var, self.request_info_var):
            label = ttk.Label(form, textvariable=variable, style="Muted.TLabel", wraplength=380)
            label.pack(fill="x", pady=3)
            info.append(label)
        def wrap_info(event):
            for label in info + [self.status_label]:
                label.configure(wraplength=max(120, event.width - 25))
            canvas.configure(scrollregion=canvas.bbox("all"))
        form.bind("<Configure>", wrap_info)
        row = ttk.Frame(form)
        row.pack(fill="x", pady=4)
        ttk.Button(row, text="打开文件夹", command=self.open_candidate_dir).pack(side="left")
        ttk.Button(row, text="编辑来源信息", command=self.edit_source).pack(side="left", padx=5)
        self.full_diff_var = tk.BooleanVar(value=False)

        right = ttk.Frame(split, padding=(12, 5))
        split.add(right, minsize=240, stretch="always")
        log_head = ttk.Frame(right)
        log_head.pack(fill="x", pady=(3,8))
        ttk.Label(log_head, text="检查记录", font=(FONT, 12, "bold")).pack(side="left")
        ttk.Checkbutton(log_head, text="  显示完整差异", variable=self.full_diff_var).pack(side="right")
        self.log = scrolledtext.ScrolledText(right, width=54, height=7, wrap="char", state="disabled",
                                             bg=NAVY, fg="#e3f1ee", relief="flat", font=("Consolas", 10),
                                             padx=12, pady=9)
        self.log.tag_configure("plus", foreground="#75ebca")
        self.log.tag_configure("minus", foreground="#ff9da7")
        self.log.tag_configure("section", foreground="#89e3e3", spacing1=5, spacing3=3)
        self.log.pack(fill="both", expand=True)
        self.optimization_var = tk.StringVar()
        opt_info = ttk.Label(right, textvariable=self.optimization_var, style="Muted.TLabel", wraplength=350)
        opt_info.pack(fill="x", pady=6)
        right.bind("<Configure>", lambda e: opt_info.configure(wraplength=max(120, e.width - 26)))
        ttk.Button(right, text="查看运行记录", command=self.show_optimization_runs).pack(anchor="w")
        row = ttk.Frame(right)
        row.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(row, text="桌面通知", variable=self.notifications_var,
                        command=self._save_ui_state).pack(side="left")
        ttk.Button(row, text="测试通知", command=self.test_notification).pack(side="left", padx=6)
        def wheel(event):
            canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
            return "break"
        def bind_wheel(widget):
            if isinstance(widget, tk.Text):
                return
            widget.bind("<MouseWheel>", wheel, add="+")
            for child in widget.winfo_children():
                bind_wheel(child)
        bind_wheel(form)

    # ---- helpers -----------------------------------------------------
    def _log(self, text: str) -> None:
        self.log.configure(state="normal")
        for line in text.rstrip().splitlines() or [""]:
            tag = "plus" if line.startswith("+") else "minus" if line.startswith("-") else (
                "section" if line.startswith(("===", "[request]", "[apply]")) else "normal"
            )
            self.log.insert("end", line + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_detail(self, text: str) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def _entry(self) -> dict | None:
        if not self.current_id:
            return None
        entry = self.data.get("builders", {}).get(self.current_id)
        return entry if isinstance(entry, dict) else None

    def _candidate(self) -> Path | None:
        text = self.candidate_var.get().strip()
        return Path(text).expanduser() if text else None

    # ---- remembered UI state ----------------------------------------
    def _restore_ui_state(self) -> None:
        """Restore the last candidate and builder used in this project."""
        last_builder = str(self.ui_config.get("last_builder_id") or "").strip()
        values = list(self.builder_combo["values"])
        if last_builder and last_builder in values:
            self.builder_var.set(last_builder)
            self.on_select()
        last_candidate = str(self.ui_config.get("last_candidate") or "").strip()
        if last_candidate and Path(last_candidate).is_file():
            self.candidate_var.set(last_candidate)

    def _save_ui_state(self) -> None:
        candidate = self._candidate()
        data = dict(self.ui_config)
        if candidate is not None and candidate.is_file():
            data["last_candidate"] = str(candidate)
        if self.current_id:
            data["last_builder_id"] = self.current_id
        data["notifications"] = bool(self.notifications_var.get())
        data["auto_approve_low_risk"] = bool(self.auto_approval_var.get())
        if data != self.ui_config:
            self.ui_config = data
            save_ui_config(self.ui_config_path, data)

    # ---- low-risk auto approval --------------------------------------
    def _auto_scan_key(self, row: dict) -> tuple:
        return (self.allowlist_path, row.get("request_id"), row.get("candidate_sha256"), row.get("_mtime"))

    def _auto_diagnostic(self, row: dict) -> tuple[str, str]:
        enabled = self.auto_approval_var.get()
        if enabled and self._auto_scan_error:
            return "本轮自动检查未完成", self._auto_scan_error
        reasons = self._auto_skips.get(self._auto_scan_key(row))
        if reasons:
            heading = "未自动通过的原因" if enabled else "上次未自动通过的原因（自动审批已关闭）"
            return heading, "\n".join("• " + reason for reason in reasons)
        if enabled:
            return "自动审批检查", "等待下一轮检查。"
        return "自动审批已关闭", "可手动审查；开启低风险自动审批后将检查此申请。"

    def _update_auto_approval_status(self) -> None:
        if self.auto_approval_var.get():
            self.auto_approval_status_var.set("每 5 秒检查")
        else:
            self.auto_approval_status_var.set("手动模式")

    def _toggle_auto_approval(self) -> None:
        if self.auto_approval_var.get():
            # A native confirmation pumps Tk events, including the periodic scan.
            # Do not expose an enabled preference until the operator confirms it.
            self.auto_approval_var.set(False)
            ok = messagebox.askyesno(
                "开启低风险自动批准？",
                "开启后，每 5 秒检查一次待审批申请。符合条件的候选会自动写入批准清单。\n\n"
                "已有 Builder 更新：核对脚本摘要、编译、改动规模和参数定义，检查新增导入、"
                "顶层函数或类的变化以及危险调用。\n\n"
                "首次注册：单独检查候选摘要、预检、注册信息及允许的输出目录；只接受可验证的"
                "简单计算或几何规划脚本。自动注册的 Builder 后续更新也要通过相应的严格检查。"
                "涉及文件、系统或求解器操作的首次注册需手动审查。\n\n"
                "未自动通过的申请会保留在待审批列表，具体原因显示在申请详情中。"
                "这些检查依赖当前账户下的文件完整性，请只为可信来源开启。",
                parent=self.root, default=messagebox.NO,
            )
            if ok:
                self.auto_approval_var.set(True)
                self._auto_skips.clear()
                self._auto_scan_error = ""
        else:
            self._log("[auto-approve] 已关闭低风险自动批准")
        self._update_auto_approval_status()
        self._save_ui_state()
        self._refresh_pending_requests()

    def _tick_auto_approval(self) -> None:
        if self.auto_approval_var.get():
            try:
                reconcile_approval_requests(self.allowlist_path)
                report = auto_approve_pending(
                    allowlist_path=self.allowlist_path,
                    approved_dir=self.approved_dir,
                    decided_by="auto-low-risk",
                )
                pending_by_id = {row["request_id"]: row for row in self.pending_requests}
                skips = {}
                for item in report.get("skipped", []):
                    # Older backends omit the revision. Use the last displayed request
                    # in that case; a changed file will be evaluated on the next tick.
                    checked = item if "_mtime" in item else pending_by_id.get(item.get("request_id"))
                    if checked is not None:
                        reasons = tuple(describe_auto_reason(r) for r in item.get("reasons", []))
                        skips[self._auto_scan_key(checked)] = reasons or ("本次检查未返回具体原因。",)
                self._auto_skips = skips
                self._auto_scan_error = ""
                approved = report.get("approved") or []
                for item in approved:
                    self._log(
                        "[auto-approve] %s %s schema: %s"
                        % (
                            item.get("builder_id"),
                            item.get("request_id", "")[:12],
                            ", ".join(item.get("schema_added") or []) or "无",
                        )
                    )
                    self._notify_from_watcher(
                        "低风险审批已自动批准",
                        "%s：%s" % (item.get("builder_id"), item.get("request_id", "")[:12]),
                    )
                if approved:
                    self.refresh()
            except Exception as exc:  # noqa: BLE001 - auto approval must never kill the UI
                error = describe_auto_reason(str(exc) or type(exc).__name__)
                if self._auto_scan_error != error:
                    self._log("[auto-approve] 检查未完成：%s" % error)
                self._auto_scan_error = error
                self._auto_skips.clear()
            self._refresh_pending_requests(reconciled=True)
        try:
            self.root.after(5000, self._tick_auto_approval)
        except tk.TclError:
            pass

    # ---- notifications / lifecycle ----------------------------------
    def test_notification(self) -> None:
        ok = windows_toast(
            "AEDT Builder Approver",
            "通知已启用：候选脚本更新或参数表缺项时，会在这里提醒你。",
        )
        self._log("[notify] test notification sent" if ok else "[notify] toast helper unavailable")

    def _notify_from_watcher(self, title: str, message: str) -> None:
        ok = windows_toast(title, message)

        def update_ui() -> None:
            self._log("[notify] %s%s" % (title, "" if ok else "（toast 不可用，使用提示音）"))
            try:
                self._refresh_pending_requests()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.root.bell()
            except Exception:  # noqa: BLE001
                pass

        try:
            self.root.after(0, update_ui)
        except Exception:  # noqa: BLE001 - window may already be closing
            pass

    # ---- approval request inbox --------------------------------------
    def _on_tab_changed(self, _event=None) -> None:
        self.shell.select()
        if self.pages.select() != str(self.editor):
            self._refresh_pending_requests()

    def _refresh_pending_requests(self, *, reconciled: bool = False) -> None:
        try:
            if not reconciled:
                reconcile_approval_requests(self.allowlist_path)
            self.pending_requests = list_pending_requests()
            live_keys = {self._auto_scan_key(row) for row in self.pending_requests}
            self._auto_skips = {key: value for key, value in self._auto_skips.items() if key in live_keys}
            self.inbox_view.update_rows(self.pending_requests)
            if self.pages.select() == str(self.history_view):
                self.history_view.update_rows(list_history())
            if self._active_request and self._active_request not in self.pending_requests:
                self._active_request = None
                self._log("[request] 此申请已变更或处理，请回到待审批列表查看最新请求。")
            self.shell.updated()
        except (OSError, ValueError, TimeoutError) as exc:
            self.shell.updated(False)
            self._log("读取审批队列失败：%s" % exc)
            self.inbox_view.count.configure(text="暂时无法刷新审批队列")
            self.history_view.count.configure(text="暂时无法刷新审批记录")
        if self._pending_refresh_after is None:
            self._pending_refresh_after = self.root.after(4000, self._scheduled_pending_refresh)

    def _scheduled_pending_refresh(self) -> None:
        self._pending_refresh_after = None
        self._refresh_pending_requests()

    def _load_request(self, row: dict) -> None:
        self._refresh_pending_requests()
        request = next((r for r in self.pending_requests if r.get("request_id") == row.get("request_id")), None)
        if not request or request != row:
            messagebox.showinfo("申请已更新", "请查看刷新后的申请，再开始审查。", parent=self.root)
            return
        builder = str(request.get("builder_id") or "")
        candidate = str(request.get("candidate") or "")
        self._active_request = request
        self._reviewed_request_id = request["request_id"]
        values = list(self.builder_combo["values"])
        if builder not in values:
            self.builder_combo["values"] = values + [builder]
        self.builder_var.set(builder)
        self.current_id = builder
        self.candidate_var.set(candidate)
        self.check_current()
        self.pages.select(self.editor)
        self._log("[request] %s · %s" % (request["request_id"][:12], builder))
        if request.get("request_type") == "schema_only":
            self.root.after_idle(self.edit_schema)

    def _reject_request(self, row: dict) -> None:
        if not messagebox.askyesno("驳回申请", "驳回 %s 的这条申请？驳回结果将保存在审批历史中。" %
                                   row.get("builder_id"), icon="warning", default="no", parent=self.root):
            return
        try:
            decide_request(row["request_id"], "denied", decided_by=getpass.getuser(),
                           allowlist_path=self.allowlist_path, expected=row)
        except (ValueError, OSError, TimeoutError) as exc:
            messagebox.showerror("驳回失败", str(exc), parent=self.root)
        self._refresh_pending_requests()

    def _delete_history(self, row: dict) -> None:
        if not messagebox.askyesno("删除历史记录", "从审批历史中删除 %s 的这条记录？已生效的审批决定仍然有效。" %
                                   row.get("builder_id"), icon="warning", default="no", parent=self.root):
            return
        try:
            delete_history(row["request_id"], expected=row)
        except (ValueError, OSError, TimeoutError) as exc:
            messagebox.showerror("删除失败", str(exc), parent=self.root)
        self._refresh_pending_requests()

    # ---- optimisation provenance ------------------------------------
    def _tick_optimization(self) -> None:
        self._refresh_optimization_runs()
        try:
            self.root.after(5000, self._tick_optimization)
        except tk.TclError:
            pass

    def _refresh_optimization_runs(self) -> None:
        try:
            self.optimization_rows = read_recent(100)
        except Exception:  # noqa: BLE001
            self.optimization_rows = []
        aster = sum(1 for row in self.optimization_rows if is_optimizer_run(row))
        manual = len(self.optimization_rows) - aster
        try:
            self.shell.items[3].count = len(self.optimization_rows) or None
            self.shell.items[3].paint()
            latest = self.optimization_rows[0] if self.optimization_rows else None
            if latest is None:
                self.optimization_var.set("最近优化/建模运行：暂无")
            else:
                source = "aster/优化系统" if is_optimizer_run(latest) else "manual/手工"
                campaign = str(latest.get("campaign_id") or "—")
                status = str(latest.get("status") or "")
                self.optimization_var.set(
                    "最近优化/建模运行：%s    来源计数：aster %d / manual %d    campaign：%s    %s"
                    % (source, aster, manual, campaign, status)
                )
        except tk.TclError:
            pass

    def show_optimization_runs(self) -> None:
        self._refresh_optimization_runs()
        dialog = tk.Toplevel(self.root)
        dialog.title("优化运行来源")
        dialog.geometry("1120x560")
        dialog.transient(self.root)
        dialog.grab_set()
        ttk.Label(
            dialog,
            text=(
                "这里显示 guard 记录的真实 builder 运行：aster/优化系统 会带 campaign 与完成门槛；"
                "manual 表示手工/诊断运行，不计入优化完成度。"
            ),
            style="Muted.TLabel",
            padding=10,
        ).pack(fill="x")
        columns = ("time", "source", "campaign", "builder", "candidate", "status", "gate")
        dialog.configure(bg=CARD)
        table = ttk.Frame(dialog)
        table.pack(fill="both", expand=True, padx=10)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        vbar = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        hbar = ttk.Scrollbar(table, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        for key, title, width in (
            ("time", "时间", 155),
            ("source", "来源", 110),
            ("campaign", "Campaign", 220),
            ("builder", "Builder", 100),
            ("candidate", "候选/运行", 250),
            ("status", "状态", 110),
            ("gate", "完成门槛", 110),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="w", stretch=key in {"campaign", "candidate"})
        tree.grid(row=0, column=0, sticky="nsew")
        row_by_iid: dict[str, dict] = {}

        def refresh() -> None:
            tree.delete(*tree.get_children())
            row_by_iid.clear()
            self._refresh_optimization_runs()
            for index, row in enumerate(self.optimization_rows):
                iid = "%s:%d" % (row.get("at_utc", "run"), index)
                row_by_iid[iid] = row
                aster = is_optimizer_run(row)
                source = "aster" if aster else "manual"
                campaign_id = str(row.get("campaign_id") or "")
                if aster and row.get("campaign_dir"):
                    gate = gate_for_campaign(str(row["campaign_dir"]))
                    gate_text = "PASS" if gate.get("passed") else "未完成"
                else:
                    gate_text = "—"
                tree.insert("", "end", iid=iid, values=(
                    str(row.get("at_utc") or ""),
                    source,
                    campaign_id or "—",
                    str(row.get("builder_id") or ""),
                    str(row.get("candidate_id") or row.get("run_id") or ""),
                    str(row.get("status") or ""),
                    gate_text,
                ))
            count = len(self.optimization_rows)
            aster_count = sum(1 for row in self.optimization_rows if is_optimizer_run(row))
            dialog.title("优化运行来源 — 共 %d 次，aster %d / manual %d" % (count, aster_count, count - aster_count))

        def open_selected() -> None:
            selection = tree.selection()
            if not selection:
                return
            row = row_by_iid.get(selection[0], {})
            target = row.get("campaign_dir") or row.get("outdir") or ""
            if target and Path(target).is_dir():
                os.startfile(target)  # noqa: S606

        refresh()
        buttons = ttk.Frame(dialog, padding=10)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="刷新", command=refresh).pack(side="left")
        ttk.Button(buttons, text="打开选中 campaign/outdir", command=open_selected).pack(side="left", padx=6)
        ttk.Button(buttons, text="关闭", command=dialog.destroy).pack(side="right")
        tree.bind("<Double-1>", lambda _event: open_selected())

    def _on_close(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
        if self._pending_refresh_after is not None:
            try:
                self.root.after_cancel(self._pending_refresh_after)
            except tk.TclError:
                pass
            self._pending_refresh_after = None
        self.root.destroy()

    # ---- chrome ------------------------------------------------------
    def _toggle_debug_mode(self) -> None:
        enabled = self.debug_mode_var.get()
        if enabled:
            self.debug_mode_var.set(False)
        if enabled and not messagebox.askyesno(
            "确认启用调试模式？",
            "调试模式仅适用于当前 Windows 账号的 ansys-aedt-debug 入口。"
            "该入口可直接使用标准建模和仿真工具，无需提交 Aster 审批。\n\n"
            "调试连接只使用由该连接创建的 AEDT 会话。"
            "请只在调试自己的项目时启用。已有审批流程和正在运行的已批准仿真会照常继续。\n\n"
            "确定要启用调试模式吗？",
            icon=messagebox.WARNING,
            default=messagebox.NO,
            parent=self.root,
        ):
            self.debug_mode_var.set(debug_mode_enabled())
            return
        try:
            set_debug_mode(enabled)
        except OSError as exc:
            messagebox.showerror("调试模式设置失败", str(exc), parent=self.root)
        self.debug_mode_var.set(debug_mode_enabled())

    # ---- paths -------------------------------------------------------
    def browse_allowlist(self) -> None:
        path = filedialog.askopenfilename(title="选择 builder allowlist", filetypes=[("JSON", "*.json"), ("All", "*.*")])
        if path:
            self.allowlist_var.set(path)
            self.refresh()

    def browse_candidate(self) -> None:
        last = str(self.ui_config.get("last_candidate") or "").strip()
        initialdir = str(Path(last).parent) if last else None
        initialfile = Path(last).name if last else None
        path = filedialog.askopenfilename(
            title="选择候选 builder 脚本",
            filetypes=[("Python", "*.py"), ("All", "*.*")],
            initialdir=initialdir,
            initialfile=initialfile,
        )
        if path:
            self._active_request = None
            self._reviewed_request_id = None
            self.candidate_var.set(path)
            self._save_ui_state()

    def open_candidate_dir(self) -> None:
        candidate = self._candidate()
        if candidate and candidate.parent.is_dir():
            os.startfile(str(candidate.parent))  # noqa: S606

    def open_allowlist_dir(self) -> None:
        if self.allowlist_path.parent.is_dir():
            os.startfile(str(self.allowlist_path.parent))  # noqa: S606

    def open_approved_dir(self) -> None:
        self.approved_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.approved_dir))  # noqa: S606

    # ---- state -------------------------------------------------------
    def refresh(self) -> None:
        try:
            new_path = Path(self.allowlist_var.get()).expanduser()
            if self.allowlist_path != new_path:
                self._auto_skips.clear()
                self._auto_scan_error = ""
                self.allowlist_path = new_path
            self.data = load_allowlist(self.allowlist_path)
            ids = sorted(self.data.get("builders", {}))
            # A pending registration is not yet in the allowlist. Keep its identity
            # across both manual refresh and other requests being auto-approved.
            if self._active_request and self.current_id and self.current_id not in ids:
                ids.append(self.current_id)
            self.builder_combo["values"] = ids
            if ids:
                self.builder_var.set(self.current_id if self.current_id in ids else ids[0])
                self.on_select()
            else:
                self.builder_var.set("")
                self.on_select()
                self.status_var.set("allowlist 中没有 builder")
        except Exception as exc:  # noqa: BLE001
            self.status_var.set("无法读取 allowlist: %s" % exc)
            self._log("错误: %r" % (exc,))

    def on_select(self) -> None:
        if (self.builder_var.get() or None) != self.current_id:
            self._active_request = None
            self._reviewed_request_id = None
            if self.current_id:
                self.candidate_var.set("")
        self.current_id = self.builder_var.get() or None
        self.check_current()
        self._update_candidate_status()

    def check_current(self) -> None:
        entry = self._entry()
        if self._active_request and self._active_request.get("request_type") == "new_builder" and not entry:
            self.status_var.set("新 Builder · 等待注册")
            self.status_label.configure(foreground=ACCENT)
            spec = self._active_request.get("new_builder") or {}
            self._set_detail("入口：%s\n输出目录：%s" % (spec.get("entrypoint", "run"), ", ".join(spec.get("output_roots") or [])))
            return
        if not entry:
            self._set_detail("")
            self.status_var.set("未选择 builder")
            return
        try:
            ok, script, expected, actual = check_builder(entry)
            self.status_var.set("已批准副本与清单一致" if ok else "文件与批准清单不一致")
            self.status_label.configure(foreground="#1b7f3a" if ok else "#b00020")
            approval = entry.get("approval") if isinstance(entry, dict) else None
            approval_line = ""
            if isinstance(approval, dict):
                approval_line = (
                    "\n上次批准: %s by %s\n请求时间: %s\n请求来源: %s"
                    % (
                        approval.get("approved_at"),
                        approval.get("approved_by"),
                        approval.get("requested_at"),
                        approval.get("requested_source"),
                    )
                )
            params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
            design_state = "已允许" if isinstance(params.get("design"), dict) else "未允许"
            self._set_detail(
                "script: %s\nallowlist sha256: %s\nactual   sha256: %s\n参数表: %d 项；design: %s%s"
                % (script, expected, actual, len(params), design_state, approval_line)
            )
            self._log("[check] %s: %s" % (self.current_id, "OK" if ok else "MISMATCH"))
        except Exception as exc:  # noqa: BLE001
            self.status_var.set("检查失败: %s" % exc)
            self._log("错误: %r" % (exc,))

    def _update_candidate_status(self) -> None:
        entry = self._entry()
        candidate = self._candidate()
        if candidate is None or not candidate.is_file():
            self.candidate_status_var.set("（未选择有效的候选文件）")
            self.request_info_var.set("请求来源：（未选择候选）")
            self.full_path_var.set("完整路径：")
            self._watch_candidate = ""
            self.request_meta = None
            self.request_meta_path = None
            self.request_meta_stale = False
            return
        self.full_path_var.set("完整路径：%s" % candidate)
        self._watch_candidate = str(candidate)
        try:
            current_hash = str((entry or {}).get("sha256", "")).lower()
            candidate_hash = sha256(candidate)
            if not entry:
                self.candidate_status_var.set("新候选文件 · SHA-256 %s" % candidate_hash[:16])
            elif candidate_hash == current_hash:
                self.candidate_status_var.set(
                    "候选与当前已批准版本一致（sha256 %s）" % candidate_hash[:16]
                )
            else:
                self.candidate_status_var.set(
                    "候选已变化：当前 %s → 候选 %s" % (current_hash[:16], candidate_hash[:16])
                )
            meta, path, stale = load_request_metadata(candidate)
            self.request_meta, self.request_meta_path = meta, path
            self.request_meta_stale = stale
            if self._active_request and self._active_request.get("candidate_sha256") == candidate_hash:
                meta = self._active_request
            source = format_source(meta)
            line = "请求来源：%s    请求时间：%s" % (source, request_time(meta, candidate))
            reason = str(meta.get("reason") or "") if meta else ""
            if reason:
                line += "\n请求说明：%s" % reason
            if stale:
                line += "\n⚠ 来源元数据里的 candidate_sha256 与当前候选不一致，请确认/重写来源信息"
            self.request_info_var.set(line)
        except Exception as exc:  # noqa: BLE001
            self.candidate_status_var.set("无法读取候选文件: %s" % exc)
            self.request_info_var.set("请求来源：（无法读取候选）")

    # ---- metadata editor --------------------------------------------
    def edit_source(self) -> None:
        candidate = self._candidate()
        if candidate is None or not candidate.is_file():
            messagebox.showwarning("缺少候选文件", "请先选择候选脚本文件。")
            return
        meta = dict(self.request_meta or {})
        meta.setdefault("platform", "DeepSeek Harness")
        meta.setdefault("session_id", "")
        meta.setdefault("session_title", "")
        meta.setdefault("reason", "")
        meta.setdefault("requested_at", request_time(None, candidate))

        dialog = tk.Toplevel(self.root)
        dialog.title("编辑请求来源 — %s" % candidate.name)
        dialog.geometry("760x420")
        dialog.transient(self.root)
        fields = [
            ("平台（如 DeepSeek Harness / Codex）", "platform"),
            ("会话 ID", "session_id"),
            ("会话标题", "session_title"),
            ("请求时间", "requested_at"),
            ("请求说明/理由", "reason"),
        ]
        vars_: dict[str, tk.StringVar] = {}
        for index, (label, key) in enumerate(fields):
            ttk.Label(dialog, text=label).grid(row=index, column=0, sticky="w", padx=8, pady=4)
            var = tk.StringVar(value=str(meta.get(key, "")))
            vars_[key] = var
            if key == "reason":
                ttk.Entry(dialog, textvariable=var).grid(row=index, column=1, sticky="ew", padx=8)
            else:
                ttk.Entry(dialog, textvariable=var).grid(row=index, column=1, sticky="ew", padx=8)
        dialog.columnconfigure(1, weight=1)

        def save() -> None:
            record = {
                "builder_id": self.current_id,
                "platform": vars_["platform"].get().strip(),
                "session_id": vars_["session_id"].get().strip(),
                "session_title": vars_["session_title"].get().strip(),
                "requested_at": vars_["requested_at"].get().strip(),
                "reason": vars_["reason"].get().strip(),
                "candidate": str(candidate),
                "candidate_sha256": sha256(candidate),
            }
            target = candidate.with_name(candidate.stem + ".approval-request.json")
            target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self._log("[source] wrote %s" % target)
            dialog.destroy()
            self._update_candidate_status()

        buttons = ttk.Frame(dialog, padding=8)
        buttons.grid(row=len(fields), column=0, columnspan=2, sticky="ew")
        ttk.Button(buttons, text="保存", command=save).pack(side="left")
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left", padx=6)

    # ---- schema editor ----------------------------------------------
    def edit_schema(self) -> None:
        entry = self._entry()
        if not entry:
            messagebox.showwarning("未选择 builder", "请先选择一个 builder。")
            return
        SchemaEditorDialog(
            self.root,
            self.current_id or "",
            entry.get("params") or {},
            self._candidate(),
            self._apply_schema,
        )

    def _apply_schema(self, params: dict) -> None:
        entry = self._entry()
        if not entry:
            raise ValueError("未选择 builder")
        commit_entry(self.allowlist_path, self.current_id, entry, {**entry, "params": params})
        self._log("[schema] %s params updated via form (%d params)" % (self.current_id, len(params)))
        messagebox.showinfo("已保存", "参数表已更新并写入 allowlist。")
        self.refresh()

    # ---- candidate check -------------------------------------------
    def check_candidate(self) -> None:
        entry = self._entry()
        candidate = self._candidate()
        request = self._active_request or self.request_meta or {}
        new_builder = request.get("request_type") == "new_builder" and not entry
        if (not entry and not new_builder) or candidate is None or not candidate.is_file():
            messagebox.showwarning("缺少文件", "请先选择 Builder 和候选脚本文件。")
            return
        entry = entry or {}
        current = Path(str(entry.get("script", "")))
        before = current.read_text(encoding="utf-8", errors="replace").splitlines() if current.is_file() else []
        after = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
        current_hash = str(entry.get("sha256", "")).lower()
        candidate_hash = sha256(candidate)
        matcher = difflib.SequenceMatcher(None, before, after)
        added = removed = blocks = 0
        changes: list[str] = []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            blocks += 1
            added += j2 - j1
            removed += i2 - i1
            for line in after[j1:j2][:3]:
                changes.append("+ " + line.strip()[:140])
            for line in before[i1:i2][:3]:
                changes.append("- " + line.strip()[:140])
        source = format_source(request)
        self._log("\n=== 首次注册检查 ===" if new_builder else "\n=== 候选检查摘要 ===")
        self._log("builder: %s" % self.current_id)
        if not new_builder:
            self._log("当前已批准: %s（%d 行, sha256 %s）" % (current, len(before), current_hash[:16]))
        self._log("候选新版本: %s（%d 行, sha256 %s）" % (candidate, len(after), candidate_hash[:16]))
        self._log("请求来源: %s" % source)
        self._log("请求时间: %s" % request_time(request, candidate))
        self._log("变更: 新增 +%d 行 / 删除 -%d 行 / 变更块 %d 处" % (added, removed, blocks))
        if changes:
            self._log("\n关键变更行（最多前 12 条）:")
            for line in changes[:12]:
                self._log(line)
        if self.full_diff_var.get():
            diff = list(
                difflib.unified_diff(before, after, fromfile=str(current), tofile=str(candidate), lineterm="")
            )
            self._log("\n=== 完整差异（最多显示 2000 行）===")
            self._log("\n".join(diff[:2000]) if diff else "(无文本差异)")
        else:
            self._log("\n（默认只看摘要；需要全文请勾选“显示完整差异”后再点“检查候选版本”）")
        self._log(
            "\n检查清单：几何/边界/端口、是否删除工程、是否额外启动 AEDT、输出路径是否越界。\n"
            "确认无误后点击“批准并更新清单”。"
        )

    # ---- approval ----------------------------------------------------
    def apply_approval(self) -> None:
        entry = self._entry()
        candidate = self._candidate()
        request = self._active_request or self.request_meta or {}
        is_new = str(request.get("request_type") or "") == "new_builder"
        if candidate is None or not candidate.is_file() or (not entry and not is_new):
            messagebox.showwarning("缺少文件", "请先选择 builder 和候选脚本文件。")
            return
        if self._reviewed_request_id and not self._active_request:
            messagebox.showinfo("申请已处理", "这条申请已结束，请从待审批列表选择新申请。", parent=self.root)
            return
        source = format_source(request)
        requested_at = request_time(request, candidate)
        reason = str(request.get("reason") or "")
        old_hash = str((entry or {}).get("sha256", "")).lower()
        new_hash = sha256(candidate)
        merged_params = dict((entry or {}).get("params") or {})
        schema_changes: list[str] = []
        try:
            merged_params, schema_changes, schema_errors = merge_schema(
                entry or {"params": {}}, candidate, request
            )
            if schema_errors:
                messagebox.showerror("参数表无法自动补全", "\n".join(schema_errors))
                return
        except Exception as exc:
            messagebox.showerror("审批失败", str(exc))
            return
        reviewed_id = self.current_id
        sections = [
            ("Builder", str(reviewed_id)),
            ("申请来源与时间", f"{source}  ·  {requested_at}"),
            ("申请原因", reason or "未填写"),
            ("候选文件", str(candidate)),
            ("当前版本 · SHA-256", old_hash or "首次注册"),
            ("候选版本 · SHA-256", new_hash),
            ("参数数量", str(len(merged_params))),
            ("自动补全的参数", ", ".join(schema_changes) if schema_changes else "无"),
        ]
        if not confirm_review(self.root, is_new=is_new, sections=sections):
            return
        if (reviewed_id != self.current_id or candidate != self._candidate()
                or (self._reviewed_request_id and self._active_request != request)):
            messagebox.showinfo("申请已更新", "请重新查看最新的申请，再确认批准。", parent=self.root)
            return
        try:
            if request.get("request_id"):
                if (request.get("builder_id") != self.current_id or
                        Path(request.get("candidate", "")).resolve() != candidate.resolve() or
                        request.get("candidate_sha256") != new_hash):
                    raise ValueError("Displayed candidate differs from approval request; refresh the inbox")
                result = apply_request(request, allowlist_path=self.allowlist_path,
                                       approved_dir=self.approved_dir, decided_by=getpass.getuser(),
                                       expected_entry=None if is_new else entry,
                                       expected_params=merged_params)
                digest, approved_at = result["sha256"], result["approved_at"]
                self._active_request = None
            else:
                target = stage_script(candidate, self.approved_dir, self.current_id, new_hash)
                staged_params, _, errors = merge_schema(entry, target, request)
                if errors or staged_params != merged_params:
                    raise ValueError("候选参数表已变更，请重新检查")
                digest = new_hash
                approved_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                meta = {**request, "candidate": str(candidate), "candidate_sha256": digest,
                        "requested_at": requested_at, "requested_source": source, "approved_at": approved_at,
                        "approved_by": getpass.getuser(), "previous_sha256": old_hash,
                        "approved_sha256": digest, "schema_added": schema_changes}
                commit_manual_entry(self.allowlist_path, self.current_id, entry, {**entry, "script": str(target.resolve()),
                             "sha256": digest, "params": merged_params, "approval": meta})
            self._log("[apply] %s · %s" % (self.current_id, digest))
            messagebox.showinfo(
                "已批准",
                "已更新 allowlist 和 approved 副本。\n\n请求来源: %s\n请求时间: %s\n批准时间: %s\nsha256: %s"
                % (source, requested_at, approved_at, digest),
            )
            self._refresh_pending_requests()
            self.refresh()
        except Exception as exc:  # noqa: BLE001
            self._log("apply 失败: %r" % (exc,))
            text = str(exc)
            self._refresh_pending_requests()
            if ("no longer pending" in text.lower()
                    or "pending request has changed" in text.lower()
                    or "already approved" in text.lower()
                    or "already superseded" in text.lower()):
                self._active_request = None
                self.refresh()
                messagebox.showinfo(
                    "请求已失效",
                    "该请求已不在待审批列表里：可能已被批准、被新请求替代，"
                    "或由另一个窗口处理。\n\n待审批列表已刷新，请重新打开并选择最新请求。",
                )
            else:
                messagebox.showerror("批准失败", text)


def self_test(allowlist: Path) -> int:
    try:
        data = load_allowlist(allowlist)
        results = {}
        ok_all = True
        for builder_id, entry in data.get("builders", {}).items():
            if not isinstance(entry, dict):
                ok_all = False
                results[builder_id] = {"ok": False, "error": "invalid entry"}
                continue
            ok, script, expected, actual = check_builder(entry)
            ok_all = ok_all and ok
            results[builder_id] = {
                "ok": ok,
                "script": script,
                "expected_sha256": expected,
                "actual_sha256": actual,
            }
        print(json.dumps({"allowlist": str(allowlist), "ok": ok_all, "builders": results}, indent=2))
        return 0 if ok_all else 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": repr(exc)}, indent=2))
        return 2


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=f"AEDT Builder Approver {VERSION}")
    parser.add_argument("--allowlist")
    parser.add_argument("--approved-dir")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--report", default="")
    parser.add_argument("--test-notify", action="store_true")
    args = parser.parse_args()
    if args.test_notify:
        return 0 if windows_toast("AEDT Builder Approver", "通知测试成功") else 1
    try:
        args.allowlist, args.approved_dir = map(str, desktop_paths(args.allowlist, args.approved_dir))
    except ValueError as exc:
        if args.self_test:
            return 2
        messagebox.showerror("无法打开审批工作台", str(exc))
        return 2
    if args.self_test:
        code = self_test(Path(args.allowlist))
        if args.report:
            try:
                allow = load_allowlist(Path(args.allowlist))
                payload = {
                    "allowlist": args.allowlist,
                    "builders": sorted(allow.get("builders", {})),
                    "exit": code,
                }
                Path(args.report).write_text(json.dumps(payload, indent=2), encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        return code
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:  # noqa: BLE001
        pass
    ApproverApp(root, Path(args.allowlist), Path(args.approved_dir))
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
