"""Navigation, presentation state and non-destructive shortcuts for Builder Approver."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from datetime import datetime

from approver_theme import ACCENT, BG, CARD, FONT, MUTED, NAVY, TEXT, NavItem
from approver_version import VERSION


def confirm_review(parent, *, is_new: bool, sections: list[tuple[str, str]]) -> bool:
    """Keep long requests readable without moving the decision buttons offscreen."""
    accepted = False
    dialog = tk.Toplevel(parent, name="review_confirmation")
    dialog.withdraw()
    dialog.title("确认批准")
    dialog.transient(parent)
    dialog.configure(bg=CARD)
    width = min(680, parent.winfo_screenwidth() - 50)
    height = min(610, parent.winfo_screenheight() - 115)
    x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    dialog.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")
    dialog.minsize(min(460, width), min(340, height))

    def approve():
        nonlocal accepted
        accepted = True
        dialog.destroy()

    title = "注册新 Builder" if is_new else "批准 Builder 更新"
    tk.Label(dialog, text=title, bg=CARD, fg=TEXT, font=(FONT, 16, "bold")).pack(
        anchor="w", padx=20, pady=(16, 2)
    )
    tk.Label(
        dialog, text="确认已完成审查后，候选版本将写入批准清单。", bg=CARD, fg=MUTED, font=(FONT, 10)
    ).pack(anchor="w", padx=20, pady=(0, 12))
    actions = tk.Frame(dialog, bg=CARD)
    actions.pack(side="bottom", fill="x", padx=20, pady=14)
    ttk.Button(
        actions,
        text="确认注册" if is_new else "确认批准",
        style="Accent.TButton",
        name="approve",
        command=approve,
    ).pack(side="right")
    cancel = ttk.Button(actions, text="返回审查", name="cancel", command=dialog.destroy)
    cancel.pack(side="right", padx=8)
    scroll = ttk.Scrollbar(dialog, orient="vertical")
    scroll.pack(side="right", fill="y", padx=(0, 20))
    body = tk.Text(
        dialog,
        name="summary",
        padx=14,
        pady=10,
        wrap="char",
        fg=TEXT,
        bg=BG,
        relief="flat",
        highlightthickness=0,
        font=(FONT, 10),
        spacing2=3,
        yscrollcommand=scroll.set,
    )
    scroll.configure(command=body.yview)
    body.pack(expand=True, fill="both", padx=(20, 0))
    body.tag_configure("label", foreground=ACCENT, font=(FONT, 9, "bold"), spacing1=7, spacing3=2)
    for label, value in sections:
        body.insert("end", label + "\n", "label")
        body.insert("end", value + "\n", ())
    body.configure(state="disabled")
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
    dialog.deiconify()
    dialog.grab_set()
    cancel.focus_set()
    parent.wait_window(dialog)
    return accepted


class Shell:
    titles = ("待审批", "审批历史", "Builder 审查", "仿真调度")

    def __init__(self, app, asset_path):
        self.app, self.root = app, app.root
        self.compact = self.short = None
        self.rail = rail = tk.Frame(self.root, width=208, bg=NAVY)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        icon = asset_path("aedt_builder_approver.ico")
        if icon.is_file():
            try:
                self.root.iconbitmap(str(icon))
            except tk.TclError:
                pass
        self.brand = tk.Frame(rail, height=96, bg=NAVY)
        self.brand.pack(fill="x")
        logo = asset_path("aedt_builder_approver_128.png")
        try:
            self.mark = tk.PhotoImage(master=self.root, file=str(logo)).subsample(3)
        except tk.TclError:
            self.mark = None
        if self.mark is not None:
            self.emblem = tk.Label(self.brand, image=self.mark, bg=NAVY, bd=0)
        else:
            self.emblem = tk.Label(self.brand, text="AB", bg=ACCENT, fg=CARD, font=("Segoe UI", 13, "bold"))
        self.name = tk.Label(
            self.brand,
            text="AEDT Builder\nApprover",
            # The logo and rail have fixed pixel widths even at high display scaling.
            font=("Segoe UI", -18, "bold"),
            fg="white",
            bg=NAVY,
            bd=0,
            justify="left",
        )
        tk.Frame(rail, bg="#24514c", height=1).pack(fill="x", padx=16)
        self.section = tk.Label(rail, text="工作区", font=(FONT, 9), fg="#8ab8ae", bg=NAVY)
        self.section.pack(anchor="w", padx=20, pady=(18, 7))
        self.items = []
        for i, (glyph, name, short) in enumerate(
            (
                ("\ue715", "待审批", "待审批"),
                ("\ue81c", "审批历史", "历史"),
                ("\ue70f", "Builder 审查", "审查"),
                ("\ue950", "仿真调度", "调度"),
            )
        ):
            self.items.append(NavItem(rail, glyph, name, short, lambda index=i: self.navigate(index)))
        self.runs = NavItem(rail, "\ue9d2", "优化运行", "运行", app.show_optimization_runs)

        self.bottom = tk.Frame(rail, bg=NAVY)
        self.bottom.pack(side="bottom", fill="x", pady=(0, 12))
        self.version = tk.Label(self.bottom, bg=NAVY, fg="#93b9b1", font=("Segoe UI", 9), text="v" + VERSION)
        self.version.pack(side="bottom", pady=(6, 1))
        self.help = NavItem(self.bottom, "\ue765", "快捷键", "帮助", self.shortcuts)
        tk.Frame(self.bottom, height=1, bg="#24514c").pack(side="top", fill="x", padx=16, pady=8)
        self.notifications = ttk.Checkbutton(
            self.bottom,
            text="  桌面通知",
            style="Bell.TCheckbutton",
            variable=app.notifications_var,
            command=app._save_ui_state,
            cursor="hand2",
        )
        self.notifications.pack(pady=(1, 3))
        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(side="right", fill="both", expand=True)
        self.header = header = tk.Frame(self.body, bg=BG, padx=22, pady=17)
        header.pack(fill="x")
        self.heading = tk.Label(header, text=self.titles[0], font=(FONT, 18, "bold"), fg=TEXT, bg=BG, bd=0)
        self.heading.grid(row=0, column=0, sticky="w")
        self.subheading = tk.Label(header, font=(FONT, 9), bg=BG, fg=MUTED, bd=0)
        self.subheading.grid(row=1, column=0, sticky="w", pady=(4, 0))
        header.columnconfigure(0, weight=1)
        self.sync = None
        self.modes = tk.Frame(header, bg=BG)
        self.modes.grid(row=0, column=1, rowspan=2, sticky="e")
        app.auto_check = ttk.Checkbutton(
            self.modes,
            text="  低风险自动审批",
            style="Header.TCheckbutton",
            variable=app.auto_approval_var,
            command=app._toggle_auto_approval,
            cursor="hand2",
        )
        app.auto_check.grid(row=0, column=0, sticky="w")
        self.auto = tk.Label(
            self.modes, textvariable=app.auto_approval_status_var, fg=MUTED, bg=BG, font=(FONT, 9), bd=0
        )
        self.auto.grid(row=1, column=0, sticky="w", padx=4)
        tk.Frame(self.modes, bg="#d1e2dd", width=1).grid(row=0, column=1, rowspan=2, padx=16, sticky="ns")
        app.debug_check = ttk.Checkbutton(
            self.modes,
            text="  调试模式",
            style="Debug.TCheckbutton",
            variable=app.debug_mode_var,
            command=app._toggle_debug_mode,
            cursor="hand2",
        )
        app.debug_check.grid(row=0, column=2, sticky="w")
        self.debug = tk.Label(self.modes, bg=BG, font=(FONT, 9), bd=0)
        self.debug.grid(row=1, column=2, padx=4, sticky="w")
        app.debug_mode_var.trace_add("write", self.mode_colors)
        app.auto_approval_var.trace_add("write", self.mode_colors)
        self.mode_colors()
        self.root.bind("<Configure>", self._resize, add="+")
        for i in range(len(self.titles)):
            self.root.bind(f"<Control-Key-{i + 1}>", lambda e, index=i: self.navigate(index))
        self.root.bind("<Control-f>", self.search)
        self.root.bind("<F5>", self.refresh)
        self.root.bind("<F1>", self.shortcuts)
        self.root.bind("<Escape>", self.escape)

    def mode_colors(self, *_):
        active = self.app.debug_mode_var.get()
        self.debug.configure(
            text="调试入口已启用" if active else "调试入口关闭", fg="#a05108" if active else MUTED
        )
        self.auto.configure(fg=ACCENT if self.app.auto_approval_var.get() else MUTED)

    def _resize(self, event):
        if event.widget != self.root or event.width < 100:
            return
        compact, short = event.width < 1030, event.height < 580
        if (compact, short) == (self.compact, self.short):
            return
        self.compact, self.short = compact, short
        self.rail.configure(width=82 if compact else 208)
        self.brand.configure(height=80 if compact else 96)
        self.emblem.place(x=20, y=40 if compact else 48, anchor="w")
        if compact:
            self.name.place_forget()
            self.notifications.pack_forget()
            self.section.configure(text="导航")
        else:
            self.name.place(x=74, y=48, anchor="w")
            self.notifications.pack(pady=(1, 3))
            self.section.configure(text="工作区")
        for item in self.items + [self.runs, self.help]:
            item.compact = compact
            item.configure(height=40 if short else 48)
            item.pack_configure(pady=1 if short else 3)
            item.paint()
        self.header.configure(padx=13 if compact else 22, pady=11 if compact else 17)
        self.app.pages.pack_configure(padx=12 if compact else 20, pady=(0, 12 if compact else 18))

    def select(self):
        index = self.app.pages.index("current")
        self.heading.configure(text=self.titles[index])
        for i, item in enumerate(self.items):
            item.selected = i == index
            item.paint()
        self.subtitle()

    def subtitle(self):
        index = self.app.pages.index("current")
        if self.current() == self.app.resources:
            self.subheading.configure(text=self.app.resources.summary, fg=MUTED)
            return
        if index == 2:
            text = "检查候选脚本、参数与来源"
        elif not self.sync:
            text = "正在读取审批队列" if self.sync is None else "读取失败，正在重试"
        else:
            text = f"{self.sync} 更新  ·  每 4 秒刷新"
        self.subheading.configure(
            text=text, fg="#aa3049" if not self.sync and self.sync is not None and index != 2 else MUTED
        )

    def updated(self, success=True):
        self.sync = datetime.now().strftime("%H:%M:%S") if success else ""
        self.items[0].count = len(self.app.pending_requests) if success else None
        self.items[0].paint()
        self.subtitle()

    def navigate(self, index):
        self.app.pages.select(index)
        return "break"

    def current(self):
        return self.app.pages.nametowidget(self.app.pages.select())

    def refresh(self, _event=None):
        if self.current() == self.app.resources:
            self.app.resources.refresh()
            return "break"
        if self.current() == self.app.editor:
            self.app.refresh()
        self.app._refresh_pending_requests()
        return "break"

    def search(self, _event=None):
        pane = self.current()
        if pane in (self.app.inbox_view, self.app.history_view):
            pane.focus_search()
            return "break"

    def escape(self, _event=None):
        pane = self.current()
        if pane in (self.app.inbox_view, self.app.history_view) and pane._expanded:
            pane.toggle_reader()
            return "break"

    def shortcuts(self, _event=None):
        dlg = tk.Toplevel(self.root)
        dlg.title("快捷键与操作")
        dlg.configure(bg=CARD)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        frame = ttk.Frame(dlg, padding=(24, 18))
        frame.pack()
        ttk.Label(frame, text="快捷键与操作", font=(FONT, 15, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 12)
        )
        for i, (key, action) in enumerate(
            (
                ("Ctrl + 1 / 2 / 3 / 4", "切换待审批、历史、Builder 审查和仿真调度"),
                ("Ctrl + F", "搜索当前列表，支持空格分隔多个关键词"),
                ("Ctrl + A / Delete", "审批历史与优化运行列表中全选或删除所选"),
                ("Ctrl / Shift + 单击", "多选或连续选择多条记录"),
                ("F5", "刷新当前页面"),
                ("↑  /  ↓", "选择上一条或下一条申请"),
                ("Enter", "待审批中打开审查，历史中展开详情"),
                ("Esc", "收起详情或清除搜索条件"),
                ("Ctrl + C", "列表中复制申请原因，详情中复制所选文字"),
                ("鼠标右键", "复制原因、Builder 名称、文件路径或请求 ID"),
                ("拖动分隔线", "调整表格列宽及详情区域高度"),
            ),
            1,
        ):
            ttk.Label(frame, text=key, foreground=ACCENT, font=(FONT, 10, "bold")).grid(
                row=i, column=0, sticky="w", pady=6, padx=(0, 28)
            )
            ttk.Label(frame, text=action).grid(row=i, column=1, sticky="w", pady=6)
        ttk.Button(frame, text="关闭", style="Accent.TButton", command=dlg.destroy).grid(
            row=i + 1, column=1, pady=(16, 2), sticky="e"
        )
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.grab_set()
        dlg.focus_set()
        return "break"
