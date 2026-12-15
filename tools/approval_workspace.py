"""Tk presentation for the operator's request inbox and decision history."""

from __future__ import annotations

import datetime
import re
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from approval_inbox import TERMINAL_STATUSES, status_label
from selection_actions import SelectionActions

from approver_theme import BG, CARD, FONT, LINE, MUTED, ACCENT, SOFT, STATUS_COLORS, SYMBOL, TEXT

TYPES = {
    "builder_change": "脚本更新",
    "new_builder": "新增 Builder",
    "schema_only": "参数变更",
}
ENDED = {"superseded": "已被后续申请取代", "expired": "已过期", "cancelled": "已取消"}

_AUTO_REASONS = {
    "unknown builder": "批准清单中没有这个 Builder。",
    "candidate file missing": "找不到候选脚本。",
    "approved script missing": "找不到清单中已批准的脚本，无法比较改动。",
    "approved script differs from the allowlist": "已批准脚本的 SHA-256 与清单不一致。",
    "candidate changed after request": "候选脚本已变更，SHA-256 与提交申请时不一致。",
    "candidate changed after the request was created": "候选脚本已变更，SHA-256 与提交申请时不一致。",
    "candidate changed since review": "候选脚本在检查后发生了变化。",
    "top-level function set changed": "脚本新增、删除或重命名了顶层函数。",
    "top-level class set changed": "脚本新增、删除或重命名了顶层类。",
    "parameter schema changed since review": "参数定义在检查后发生了变化。",
    "approved builder changed since this request": "已批准的 Builder 在申请提交后发生了变化。",
    "builder entry changed since review": "清单中的 Builder 在检查后发生了变化。",
    "builder entry changed since review; refresh before approving": "清单中的 Builder 在检查后发生了变化，请刷新后重新审查。",
    "request is not pending": "此申请已结束。",
    "request is no longer pending; refresh the inbox": "此申请已结束，请刷新待审批列表。",
    "pending request has changed; refresh the inbox": "此申请在检查后发生了变化，请刷新待审批列表。",
    "request has no valid candidate/builder": "申请缺少有效的候选脚本或 Builder 标识。",
    "new-builder request must not have an existing entry": "所申请的 Builder 已经注册。",
    "new-builder request has no entry metadata": "首次注册缺少入口定义。",
    "new-builder request needs absolute output_roots": "首次注册需要填写输出目录的绝对路径。",
    "allowlist must contain a builders object": "批准清单缺少有效的 builders 对象。",
}
_AUTO_REASON_PREFIXES = {
    "new imports": "脚本引入了新的模块",
    "dangerous calls/attributes": "发现需要人工确认的调用或属性",
    "schema invalid": "参数定义未通过校验",
    "schema is not valid": "参数定义未通过校验",
    "cannot read allowlist": "无法读取批准清单",
    "candidate does not compile": "候选脚本编译失败",
    "AST parse failed": "无法解析脚本语法",
}


def describe_auto_reason(reason: str) -> str:
    """Translate known policy messages while retaining evidence like module or file names."""
    if reason in _AUTO_REASONS:
        return _AUTO_REASONS[reason]
    code, separator, detail = reason.partition(": ")
    if separator and code in _AUTO_REASON_PREFIXES:
        return f"{_AUTO_REASON_PREFIXES[code]}：{detail}"
    lines = re.fullmatch(r"diff too large: (\d+) changed lines", reason)
    if lines:
        return f"改动超出自动审批范围，合计增删 {lines[1]} 行。"
    registered = re.fullmatch(r"builder (.+) is already registered", reason)
    if registered:
        return f"Builder {registered[1]} 已经注册。"
    if reason.startswith("unknown builder "):
        return "批准清单中没有这个 Builder：" + reason.removeprefix("unknown builder ")
    return reason


def display_time(value: str) -> str:
    try:
        return (
            datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
    except (ValueError, TypeError, OverflowError, AttributeError):
        return value or "—"


def matches(row, query, choice, history):
    label = status_label(row)
    kind = TYPES.get(row.get("request_type"), row.get("request_type") or "—")
    if history:
        if choice == "其他通过":
            if label in STATUS_COLORS or row.get("status") != "approved":
                return False
        elif choice != "全部状态" and choice != label:
            return False
    elif choice != "全部类型" and choice != kind:
        return False
    if not query.strip():
        return True
    content = [label, kind, ENDED.get(row.get("status"), "")]
    content += [
        str(row.get(k) or "")
        for k in (
            "builder_id",
            "candidate",
            "reason",
            "request_id",
            "session_id",
            "session_title",
            "platform",
            "decided_by",
            "requested_at",
            "decided_at",
            "decision_note",
            "note",
        )
    ]
    text = " ".join(content).casefold()
    return all(token in text for token in query.casefold().split())


class RequestPane(ttk.Frame):
    """Filter the local view only. Actions always resolve to the visible request ID."""

    def __init__(self, parent, *, history, refresh, review, reject, remove, auto_check):
        super().__init__(parent, style="Bg.TFrame")
        self.history = history
        self.rows = {}
        self._source = {}
        self._sort = None
        self._descending = False
        self._expanded = False
        self._copy_timer = None
        self.review, self.reject, self.remove = review, reject, remove
        self.auto_check = auto_check
        self.split = tk.PanedWindow(
            self,
            orient="vertical",
            bg=BG,
            sashwidth=13,
            sashrelief="flat",
            sashcursor="sb_v_double_arrow",
            borderwidth=0,
            showhandle=False,
            opaqueresize=True,
        )
        self.split.pack(fill="both", expand=True)
        table = self.table = ttk.Frame(self.split, style="Card.TFrame", padding=(14, 12, 14, 11))
        self.split.add(table, minsize=135, stretch="always")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(table)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(1, 12))
        toolbar.columnconfigure(0, weight=1)
        box = ttk.Frame(toolbar, style="Search.TFrame", padding=(10, 6, 6, 6))
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(1, weight=1)
        box.rowconfigure(0, weight=1)
        glass = tk.Label(box, text="\ue721", font=(SYMBOL, 11), fg=MUTED, bd=0)
        glass.grid(row=0, column=0, padx=(0, 8))
        self.query = tk.StringVar()
        self.search = tk.Entry(
            box,
            textvariable=self.query,
            width=8,
            font=(FONT, 10),
            relief="flat",
            bd=0,
            highlightthickness=0,
            fg=TEXT,
            insertbackground=TEXT,
        )
        self.search.grid(row=0, column=1, sticky="nsew")
        self.hint = tk.Label(
            self.search, text="搜索 Builder、申请原因或来源", font=(FONT, 10), fg=MUTED, anchor="w", bd=0
        )
        self.clear = tk.Label(box, text="Ctrl + F", font=("Segoe UI", 9), fg=MUTED, bd=0, cursor="hand2")
        self.clear.grid(row=0, column=2, padx=(5, 4))
        for widget in (self.hint, box, glass):
            widget.bind("<Button-1>", lambda e: self.focus_search())

        def paint_search(_event=None):
            focused = self.focus_get() == self.search
            box.configure(style="SearchOn.TFrame" if focused else "Search.TFrame")
            for widget in (glass, self.search, self.hint, self.clear):
                widget.configure(bg=CARD if focused else "#f6faf9")
            self.clear.configure(text="清空" if self.query.get() else "Ctrl + F")
            if self.query.get() or focused:
                self.hint.place_forget()
            else:
                self.hint.place(x=0, rely=0.5, relwidth=1, anchor="w")

        self.search.bind("<FocusIn>", paint_search)
        self.search.bind("<FocusOut>", paint_search)
        self.search.bind("<Return>", self._focus_table)
        self.search.bind("<Down>", self._focus_table)
        self.search.bind("<Escape>", lambda e: self.reset_filters())
        self.clear.bind("<Button-1>", lambda e: (self.query.set(""), self.focus_search()))
        self.query.trace_add("write", lambda *_: (paint_search(), self._filter()))
        paint_search()
        choices = ["全部状态", *STATUS_COLORS, "其他通过"] if history else ["全部类型", *TYPES.values()]
        self.choice = tk.StringVar(value=choices[0])
        self.filter = ttk.Combobox(
            toolbar, values=choices, textvariable=self.choice, width=11, state="readonly", cursor="hand2"
        )
        self.filter.grid(row=0, column=1, sticky="ns", padx=(10, 0))
        self.filter.bind("<MouseWheel>", lambda e: "break")
        self.choice.trace_add("write", lambda *_: self._filter())
        self.count = ttk.Label(toolbar, style="Muted.TLabel", font=(FONT, 9))
        self.count.grid(row=0, column=2, padx=12)
        ttk.Button(toolbar, text="刷新", command=refresh, style="Secondary.TButton").grid(
            row=0, column=4, sticky="ns"
        )
        specs = [
            ("builder", "Builder", 186),
            ("reason", "申请原因", 330),
            ("type", "申请类型", 126),
            ("time", "申请时间", 171),
            ("source", "来源", 145),
            ("candidate", "候选文件", 322),
        ]
        if history:
            specs.insert(2, ("decision", "处理时间", 170))
        self.headings = {"#0": "审批状态", **{k: t for k, t, _ in specs}}
        self.tree = ttk.Treeview(
            table,
            columns=[k for k, _, _ in specs],
            show="tree headings",
            style="Approvals.Treeview",
            selectmode="extended" if history else "browse",
            height=6,
        )
        style = ttk.Style(self)
        style.configure("Approvals.Treeview", indent=0)
        style.layout(
            "Approvals.Treeview.Item",
            [
                (
                    "Treeitem.padding",
                    {
                        "sticky": "nswe",
                        "children": [
                            ("Treeitem.image", {"side": "left", "sticky": "w"}),
                            ("Treeitem.text", {"side": "left", "sticky": "w"}),
                        ],
                    },
                )
            ],
        )
        for key, title, width in [("#0", "审批状态", 110), *specs]:
            self.tree.heading(key, text=title, anchor="w", command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=width, minwidth=66, stretch=False, anchor="w")
        self.dots = {}
        for label, (fg, bg) in {**STATUS_COLORS, "unknown": (MUTED, SOFT)}.items():
            dot = tk.PhotoImage(master=self, width=25, height=16)
            for x in range(5, 21):
                for y in range(16):
                    d = (x - 12) ** 2 + (y - 8) ** 2
                    if d <= 48:
                        dot.put(fg if d <= 14 else bg, (x, y))
            self.dots[label] = dot
        self.tree.grid(row=1, column=0, sticky="nsew")
        self._text_font = tkfont.Font(root=self, family=FONT, size=10)
        self.tree.bind("<ButtonRelease-1>", lambda e: self.after_idle(self._fit_columns))
        self.tree.tag_configure("alternate", background="#f7fbfa")
        for axis, side, row, col, stick in (("x", "horizontal", 2, 0, "ew"), ("y", "vertical", 1, 1, "ns")):
            bar = ttk.Scrollbar(table, orient=side, command=getattr(self.tree, axis + "view"))
            self.tree.configure(**{axis + "scrollcommand": bar.set})
            bar.grid(row=row, column=col, sticky=stick)
        self.empty = ttk.Frame(self.tree)
        self.empty_icon = tk.Canvas(
            self.empty, width=116, height=86, background=CARD, bd=0, highlightthickness=0
        )
        self.empty_icon.pack()
        self.empty_icon.create_oval(17, 2, 99, 84, fill="#e3f6f1", outline="")
        for x, y, r, color in ((16, 19, 3, "#71cda9"), (102, 61, 3, "#85e2ca"), (108, 28, 2, "#82cfd1")):
            self.empty_icon.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="")
        self.empty_icon.create_polygon(35, 21, 75, 15, 82, 63, 42, 69, fill="#abe8db", outline="#79cbbb")
        self.empty_icon.create_rectangle(39, 20, 78, 67, fill=CARD, outline="#15947a", width=2)
        for y, w in ((31, 22), (40, 16), (49, 11)):
            self.empty_icon.create_line(47, y, 47 + w, y, fill="#74c4b8", width=3, capstyle="round")
        self.empty_icon.create_oval(61, 44, 88, 71, fill=ACCENT, outline=CARD, width=2)
        self.empty_icon.create_line(69, 57, 73, 61, 80, 53, fill=CARD, width=2, capstyle="round")
        self.empty_title = ttk.Label(self.empty, font=(FONT, 13, "bold"))
        self.empty_title.pack(pady=(8, 4))
        self.empty_hint = ttk.Label(self.empty, style="Muted.TLabel")
        self.empty_hint.pack()
        self.reset_button = ttk.Button(
            self.empty, text="清除筛选", command=self.reset_filters, style="Ghost.TButton"
        )
        self.tree.bind("<<TreeviewSelect>>", self._show_details)
        if history:
            self.actions = SelectionActions(
                toolbar,
                self.tree,
                lambda: self.rows,
                self.remove,
                eligible=lambda row: row.get("status") in TERMINAL_STATUSES,
            )
            self.actions.grid(row=0, column=3, sticky="ns", padx=(7, 7))
        self.tree.bind("<Button-3>", self._context)
        self.tree.bind("<Control-c>", lambda e: self._copy("reason"))
        self.tree.bind("<Escape>", lambda e: self.reset_filters())
        self.tree.bind("<Double-1>", self._double_click)
        self.tree.bind("<Return>", lambda e: self.toggle_reader() if history else self._act(self.review))
        self.tree.bind("<Configure>", self._fit_empty)
        reader = self.reader = ttk.Frame(self.split, style="Card.TFrame", padding=(17, 12, 17, 14))
        self.split.add(reader, minsize=152, stretch="always")
        head = ttk.Frame(reader)
        head.pack(fill="x", pady=(0, 10))
        head.columnconfigure(1, weight=1)
        self.badge = tk.Label(head, font=(FONT, 9, "bold"), padx=8, pady=3, bd=0)
        self.badge.grid(row=0, column=0, padx=(0, 10))
        self.title = ttk.Label(head, font=(FONT, 12, "bold"), width=1)
        self.title.grid(row=0, column=1, sticky="ew")
        self.copy = ttk.Button(
            head, text="复制原因", style="Ghost.TButton", command=lambda: self._copy("reason")
        )
        self.copy.grid(row=0, column=2, padx=2)
        self.expand = ttk.Button(head, text="展开", style="Secondary.TButton", command=self.toggle_reader)
        self.expand.grid(row=0, column=3, padx=4)
        self.primary = ttk.Button(
            head, text="开始审查", style="Accent.TButton", command=lambda: self._act(self.review)
        )
        if history:
            self.secondary = self.actions.delete
            self.reader_delete = ttk.Button(
                head, text="删除记录", style="Danger.TButton", command=self.actions.delete_selected
            )
        else:
            self.secondary = ttk.Button(
                head, text="驳回", style="Danger.TButton", command=lambda: self._act(self.reject)
            )
            self.secondary.grid(row=0, column=4, padx=4)
            self.primary.grid(row=0, column=5, padx=(4, 0))
        tk.Frame(reader, bg=LINE, height=1).pack(fill="x")
        box = ttk.Frame(reader)
        box.pack(fill="both", expand=True, pady=(8, 0))
        self.details = tk.Text(
            box,
            wrap="char",
            height=8,
            width=1,
            padx=4,
            pady=2,
            bg=CARD,
            fg=TEXT,
            relief="flat",
            font=(FONT, 11),
            spacing2=5,
            highlightthickness=0,
            selectbackground="#a4ded1",
            selectforeground=TEXT,
        )
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.details.yview)
        scroll.pack(side="right", fill="y")
        self.details.configure(yscrollcommand=scroll.set)
        self.details.pack(side="left", fill="both", expand=True)
        self.details.tag_configure("label", font=(FONT, 9, "bold"), foreground=ACCENT, spacing3=4)
        self.details.tag_configure("auto", font=(FONT, 10, "bold"), foreground="#975006", spacing3=3)
        self.details.tag_configure("note", font=(FONT, 10), foreground="#844916", spacing2=3)
        self.details.tag_configure("meta", font=(FONT, 9), foreground=MUTED, spacing1=2)
        self.details.tag_configure("quiet", font=(FONT, 9), foreground=MUTED)
        self.bind("<Configure>", self._resize)
        self.update_rows([])

    def _resize(self, event):
        if event.widget != self:
            return
        if self.history:
            self.hint.configure(text="搜索申请" if event.width < 930 else "搜索 Builder、申请原因或来源")
        if event.width < 715:
            self.copy.grid_remove()
        else:
            self.copy.grid()
        if event.width < (825 if self.history else 575):
            self.count.grid_remove()
        else:
            self.count.grid()

    def _fit_empty(self, event):
        if event.height < 270:
            self.empty_icon.pack_forget()
        else:
            self.empty_icon.pack(before=self.empty_title)

    def focus_search(self):
        if self._expanded:
            self.toggle_reader()
        self.search.focus_set()
        self.search.select_range(0, "end")

    def _focus_table(self, event=None):
        self.tree.focus_set()
        if self.tree.selection():
            self.tree.see(self.tree.selection()[0])
        return "break"

    def reset_filters(self):
        self._resetting = True
        try:
            self.query.set("")
            self.choice.set(self.filter["values"][0])
        finally:
            self._resetting = False
        self._filter()
        self._focus_table()
        return "break"

    def toggle_reader(self):
        if not self.selected_row():
            return
        if self._expanded:
            self.split.paneconfigure(self.table, hide=False)
            self.expand.configure(text="展开")
            if self.history:
                self.reader_delete.grid_remove()
            self._focus_table()
        else:
            if self.history:
                # Expanded mode displays one record. Never delete other hidden selections.
                active = self.selected_row()["request_id"]
                self.tree.selection_set(active)
                self.tree.focus(active)
                self._show_details()
                self.reader_delete.grid(row=0, column=4, padx=4)
            self.split.paneconfigure(self.table, hide=True)
            self.expand.configure(text="收起")
            self.details.focus_set()
        self._expanded = not self._expanded

    def _copy(self, field, row=None):
        row = row or self.selected_row()
        if row and row.get(field):
            self.clipboard_clear()
            self.clipboard_append(str(row[field]))
            self.copy.configure(text="已复制")
            if self._copy_timer:
                self.after_cancel(self._copy_timer)
            self._copy_timer = self.after(1400, self._reset_copy)
        return "break"

    def _reset_copy(self):
        self.copy.configure(text="复制原因")
        self._copy_timer = None

    def _context(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.rows:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.tree.focus(iid)
        row = self.rows[iid]
        if hasattr(self, "_menu"):
            self._menu.destroy()
        menu = self._menu = tk.Menu(self, tearoff=False, font=(FONT, 10))
        for name, key in (
            ("复制申请原因", "reason"),
            ("复制 Builder 名称", "builder_id"),
            ("复制候选路径", "candidate"),
            ("复制请求 ID", "request_id"),
        ):
            menu.add_command(
                label=name,
                command=lambda k=key: self._copy(k, row),
                state="normal" if row.get(key) else "disabled",
            )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def selected_row(self):
        ids = self.tree.selection()
        focus = self.tree.focus()
        return self.rows.get(focus if focus in ids else ids[0]) if ids else None

    def _act(self, action):
        row = self.selected_row()
        if row:
            action(row)

    def _double_click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid in self.rows and self.tree.identify_region(event.x, event.y) in {"cell", "tree"}:
            self.tree.selection_set(iid)
            if self.history:
                self.toggle_reader()
            else:
                self._act(self.review)
            return "break"

    def sort_by(self, key):
        self._descending = not self._descending if self._sort == key else key in ("time", "decision")
        self._sort = key
        for col, name in self.headings.items():
            suffix = ("  ▼" if self._descending else "  ▲") if col == key else ""
            self.tree.heading(col, text=name + suffix)
        self._filter()

    def _cell(self, row, key):
        if key == "#0":
            return status_label(row)
        if key == "time":
            return display_time(row.get("requested_at") or "")
        if key == "decision":
            return display_time(row.get("decided_at") or row.get("superseded_at") or "")
        if key == "type":
            return TYPES.get(row.get("request_type"), row.get("request_type") or "—")
        field = {"builder": "builder_id", "source": "platform"}.get(key, key)
        return " ".join(str(row.get(field) or "—").splitlines())

    def _values(self, row, widths):
        values = []
        for key, width in widths.items():
            text = self._cell(row, key)
            if key in ("builder", "reason", "candidate", "source"):
                max_width = width - 17
                snippet = text[:max_width]
                if len(snippet) < len(text) or self._text_font.measure(snippet) > max_width:
                    lo, hi = 0, len(snippet)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        if self._text_font.measure(snippet[:mid] + "…") <= max_width:
                            lo = mid
                        else:
                            hi = mid - 1
                    text = snippet[:lo] + "…"
            values.append(text)
        return values

    def _fit_columns(self):
        if self.rows and self.tree.winfo_exists():
            widths = {k: self.tree.column(k, "width") for k in self.tree["columns"]}
            if widths != self._widths:
                for iid, row in self.rows.items():
                    self.tree.item(iid, values=self._values(row, widths))
                self._widths = widths

    def update_rows(self, rows):
        self._source = {str(r["request_id"]): r for r in rows if r.get("request_id")}
        self._filter()

    def _filter(self):
        if getattr(self, "_resetting", False):
            return
        query, choice = self.query.get(), self.choice.get()
        filter_changed = (query, choice) != getattr(self, "_last_filter", None)
        self._last_filter = (query, choice)
        entries = [(i, r) for i, r in self._source.items() if matches(r, query, choice, self.history)]
        if self._sort:
            entries.sort(key=lambda pair: self._cell(pair[1], self._sort).casefold(), reverse=self._descending)
        fresh = dict(entries)
        total = len(self._source)
        selected = self.tree.selection()
        focus = self.tree.focus()
        if fresh != self.rows or list(fresh) != list(self.rows):
            had_rows = bool(self.rows)
            keep = [
                key
                for key in selected
                if key in fresh
                and (
                    self.rows.get(key) == fresh[key]
                    or (len(selected) == 1 and self.rows[key].get("status") == "pending")
                )
            ]
            self._widths = {k: self.tree.column(k, "width") for k in self.tree["columns"]}
            for iid in self.rows.keys() - fresh.keys():
                self.tree.delete(iid)
            for index, (iid, row) in enumerate(entries):
                label = status_label(row)
                appearance = dict(
                    values=self._values(row, self._widths),
                    text=label,
                    tags=("alternate",) if index % 2 else (),
                    image=self.dots.get(label, self.dots["unknown"]),
                )
                if self.tree.exists(iid):
                    self.tree.item(iid, **appearance)
                    self.tree.move(iid, "", index)
                else:
                    self.tree.insert("", index, iid=iid, **appearance)
            self.rows = fresh
            lost = not keep
            if lost and self._expanded:
                self._expanded = False
                self.split.paneconfigure(self.table, hide=False)
                self.expand.configure(text="展开")
                if self.history:
                    self.reader_delete.grid_remove()
            if keep:
                self.tree.selection_set(*keep)
                self.tree.focus(focus if focus in keep else keep[0])
            elif fresh and (not self.history or not had_rows or filter_changed):
                item = next(iter(fresh))
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.see(item)
            elif self.tree.selection():
                self.tree.selection_remove(*self.tree.selection())
        if fresh:
            self.empty.place_forget()
        else:
            if total:
                self.empty_title.configure(text="没有匹配的申请")
                self.empty_hint.configure(text="换个关键词或清除筛选条件")
                self.reset_button.pack(pady=(8, 0))
            else:
                self.empty_title.configure(text="暂无审批记录" if self.history else "没有待审批的申请")
                self.empty_hint.configure(
                    text="处理过的申请会显示在这里" if self.history else "新申请会自动显示在这里，无需手动刷新"
                )
                self.reset_button.pack_forget()
            self.empty.place(relx=0.5, rely=0.55, anchor="center")
        if getattr(self, "_has_rows", None) != bool(fresh):
            self.split.paneconfigure(self.reader, hide=not bool(fresh))
            self._has_rows = bool(fresh)
        self._show_details()

    def _show_details(self, _event=None):
        row = self.selected_row()
        pending = bool(row and row.get("status") == "pending")
        self.primary.state(["!disabled"] if pending and not self.history else ["disabled"])
        visible, total = len(self.rows), len(self._source)
        counter = f"{visible} / {total} 条" if visible != total else f"共 {total} 条"
        if self.history:
            self.actions.sync()
            self.reader_delete.state(["!disabled"] if row and not pending else ["disabled"])
            n = len(self.tree.selection())
            if n:
                counter = f"已选 {n} / {visible} 条"
                keep = sum(item.get("status") == "pending" for item in self.actions.selection())
                if keep and n > 1:
                    counter = f"已选 {n} 条 · 保留待审批 {keep} 条"
        else:
            self.secondary.state(["!disabled"] if pending else ["disabled"])
        self.count.configure(text=counter)
        self.expand.state(["!disabled"] if row else ["disabled"])
        self.copy.state(["!disabled"] if row and row.get("reason") else ["disabled"])
        diagnostic = self.auto_check(row) if pending else None
        if (row, diagnostic) == getattr(self, "_rendered", object()):
            return
        self._rendered = (row, diagnostic)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        if not row:
            self.badge.configure(text="", bg=CARD)
            self.title.configure(text="请选择记录" if self.rows else "")
        if row:
            label = status_label(row)
            fg, bg = STATUS_COLORS.get(label, (MUTED, SOFT))
            self.badge.configure(text=label, bg=bg, fg=fg)
            self.title.configure(text=row.get("builder_id") or "申请详情")
            highlight = bool(diagnostic and diagnostic[0] not in ("自动审批已关闭", "自动审批检查"))
            if highlight:
                heading, explanation = diagnostic
                self.details.insert("end", heading + "\n", "auto")
                self.details.insert("end", explanation + "\n\n", "note")
            self.details.insert("end", "申请原因\n", "label")
            self.details.insert("end", str(row.get("reason") or "申请人未填写原因。"))
            note = row.get("decision_note") or row.get("note") or ENDED.get(row.get("status"))
            if note:
                self.details.insert("end", "\n\n处理说明\n", "label")
                self.details.insert("end", str(note))
            if diagnostic and not highlight:
                self.details.insert("end", "\n\n" + "  ·  ".join(diagnostic), "quiet")
            meta = [
                ("Builder", row.get("builder_id")),
                ("申请类型", self._cell(row, "type")),
                ("候选文件", row.get("candidate")),
                (
                    "来源",
                    " / ".join(str(row[k]) for k in ("platform", "session_title", "session_id") if row.get(k)),
                ),
                ("申请时间", row.get("requested_at")),
                ("处理时间", row.get("decided_at") or row.get("superseded_at")),
                ("处理人", row.get("decided_by") or row.get("approved_by")),
                ("请求 ID", row.get("request_id")),
            ]
            self.details.insert("end", "\n\n申请信息\n", "label")
            self.details.insert("end", "\n".join(f"{k}    {v}" for k, v in meta if v), "meta")
        self.details.configure(state="disabled")
        self.details.yview_moveto(0)
