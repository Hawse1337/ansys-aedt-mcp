"""Tk presentation for the operator's request inbox and decision history."""
from __future__ import annotations

import datetime
import re
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from approval_inbox import status_label

BG = "#f0f4f4"
CARD = "#ffffff"
NAVY = "#122e36"
TEAL = "#086b62"
TEXT = "#173239"
MUTED = "#506970"
LINE = "#cedcda"
SOFT = "#e8f1ef"
FONT = "Microsoft YaHei UI"
STATUS_COLORS = {
    "未审批": ("#805316", "#fff2d7"),
    "手动通过": ("#185b4e", "#dbf1e7"),
    "自动通过": ("#175d84", "#e0f0fb"),
    "驳回": ("#913d43", "#f9e5e4"),
}
TYPES = {
    "builder_change": "脚本更新", "new_builder": "新增 Builder",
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


def apply_modern_style(root: tk.Tk) -> None:
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=(FONT, 10), foreground=TEXT, background=CARD)
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("Bg.TFrame", background=BG)
    style.configure("TLabelframe", bordercolor=LINE, relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", foreground=TEAL, font=(FONT, 10, "bold"))
    style.configure("TButton", padding=(12, 6), borderwidth=0, relief="flat",
                    background=SOFT, foreground=TEXT)
    style.map("TButton", background=[("disabled", "#f0f3f2"), ("pressed", "#c0d7d3"), ("active", "#d8e7e4")],
              foreground=[("disabled", "#718481")])
    for name, bg, fg, hover in (
        ("Accent", TEAL, "white", "#04564f"), ("Danger", "#f7eae7", "#8f3537", "#f0d8d5"),
        ("Secondary", SOFT, TEXT, "#d8e7e4"),
    ):
        style.configure(name + ".TButton", background=bg, foreground=fg)
        style.map(name + ".TButton",
                  background=[("disabled", "#eef2f1"), ("active", hover)],
                  foreground=[("disabled", "#7a8986"), ("!disabled", fg)])
    style.configure("TEntry", padding=5, bordercolor=LINE, fieldbackground=CARD)
    style.configure("TCombobox", padding=4, bordercolor=LINE)
    style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=0)
    style.layout("TNotebook", [("Notebook.client", {"sticky": "nswe"})])
    tab_images = []
    for color in (BG, TEAL):
        image = tk.PhotoImage(master=root, width=6, height=6)
        image.put(color, to=(0, 0, 6, 6))
        tab_images.append(image)
    root._approver_tab_images = tab_images
    style.element_create("Approver.tab", "image", tab_images[0], ("selected", tab_images[1]),
                         border=2, sticky="nswe")
    style.layout("TNotebook.Tab", [("Approver.tab", {"sticky": "nswe", "children": [
        ("Notebook.padding", {"sticky": "nswe", "children": [
            ("Notebook.focus", {"sticky": "nswe", "children": [("Notebook.label", {"sticky": ""})]})
        ]})
    ]})])
    style.configure("TNotebook.Tab", background=BG, foreground=MUTED, padding=(16, 8),
                    font=(FONT, 10, "bold"), borderwidth=0)
    style.map("TNotebook.Tab", background=[("selected", TEAL), ("active", SOFT)],
              foreground=[("selected", "white")],
              bordercolor=[("selected", TEAL), ("!selected", BG)],
              lightcolor=[("selected", TEAL), ("!selected", BG)],
              darkcolor=[("selected", TEAL), ("!selected", BG)])
    style.configure("Treeview", rowheight=tkfont.Font(root=root, family=FONT, size=10).metrics("linespace") + 12,
                    background=CARD, fieldbackground=CARD, foreground=TEXT, borderwidth=0)
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.map("Treeview", background=[("selected", "#cbe8e3")], foreground=[("selected", "#103f3e")])
    style.configure("Treeview.Heading", background="#e6eeec", foreground="#365751",
                    padding=(6, 7), relief="flat", font=(FONT, 9, "bold"))
    style.map("Treeview.Heading", background=[("active", "#d6e6e2")])
    style.configure("TScrollbar", background="#b9ceca", troughcolor="#f0f5f3", bordercolor="#e5eeeb",
                    lightcolor="#b9ceca", darkcolor="#b9ceca", arrowcolor="#56756d", borderwidth=0, arrowsize=12)
    # Supply an actual check mark on all themes, including Windows classic.
    size = max(17, round(root.winfo_fpixels("13p")))
    marks = []
    for selected in (False, True):
        img = tk.PhotoImage(master=root, width=size + 5, height=size)
        edge = TEAL if selected else "#748b87"
        img.put(edge, to=(1, 1, size - 1, size - 1))
        img.put(TEAL if selected else CARD, to=(2, 2, size - 2, size - 2))
        if selected:
            for x in range(round(.21 * size), round(.8 * size)):
                ratio = x / size
                y = (.47 + (ratio - .21)) if ratio < .42 else (.68 - (ratio - .42) * 1.13)
                top = round(y * size)
                img.put("white", to=(x, top - 1, x + 1, top + max(1, round(size / 12))))
        marks.append(img)
    root._approver_check_marks = marks
    style.element_create("Approver.indicator", "image", marks[0], ("selected", marks[1]), sticky="w")
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Approver.indicator", {"side": "left"}),
        ("Checkbutton.focus", {"side": "left", "children": [("Checkbutton.label", {"sticky": "nswe"})]}),
    ]})])
    style.map("TCheckbutton", background=[("active", CARD)])
    style.configure("Header.TCheckbutton", background=NAVY, foreground="white", padding=5)
    style.map("Header.TCheckbutton", background=[("active", "#21434a")])


def display_time(value: str) -> str:
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError):
        return value or "—"


class RequestPane(ttk.Frame):
    """Split queue and detail reader. Tk handles both sash and column dragging."""
    def __init__(self, parent, *, history, refresh, review, reject, remove, auto_check):
        super().__init__(parent, padding=(14, 10, 14, 12))
        self.history = history
        self.rows = {}
        self.review, self.reject, self.remove = review, reject, remove
        self.auto_check = auto_check
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", pady=(0, 9))
        self.count = ttk.Label(toolbar, font=(FONT, 13, "bold"))
        self.count.pack(side="left")
        ttk.Button(toolbar, text="刷新", command=refresh).pack(side="right")
        self.split = tk.PanedWindow(self, orient="vertical", bg=LINE,
                                    sashwidth=8, sashrelief="flat", sashcursor="sb_v_double_arrow",
                                    borderwidth=0, showhandle=False, opaqueresize=True)
        self.split.pack(fill="both", expand=True)
        table = ttk.Frame(self.split)
        self.split.add(table, minsize=80, stretch="always")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        column_specs = [
            ("builder", "Builder", 170), ("reason", "申请原因", 365),
            ("time", "申请时间", 170), ("type", "申请类型", 120),
            ("candidate", "候选文件", 300), ("source", "来源", 180),
        ]
        if history:
            column_specs.insert(2, ("decision", "处理时间", 170))
        self.tree = ttk.Treeview(table, columns=[x[0] for x in column_specs], show="tree headings",
                                 style="Approvals.Treeview", selectmode="browse", height=8)
        # Use the native tree column for an accessible label plus a small colored status mark.
        style = ttk.Style(self)
        style.configure("Approvals.Treeview", indent=0)
        style.layout("Approvals.Treeview.Item", [("Treeitem.padding", {
            "sticky": "nswe", "children": [("Treeitem.image", {"side": "left", "sticky": "w"}),
                                          ("Treeitem.text", {"side": "left", "sticky": "w"})],
        })])
        self.tree.heading("#0", text="审批状态", anchor="w")
        self.tree.column("#0", width=104, minwidth=64, stretch=False, anchor="w")
        self.dots = {}
        for name, (fg, _) in {**STATUS_COLORS, "unknown": (MUTED, SOFT)}.items():
            dot = tk.PhotoImage(master=self, width=21, height=13)
            for x in range(3, 18):
                for y in range(13):
                    if (x - 10)**2 + (y - 6)**2 <= 11:
                        dot.put(fg, (x, y))
            self.dots[name] = dot
        for key, title, width in column_specs:
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=width, minwidth=55, stretch=False, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.tag_configure("alternate", background="#f5f8f7")
        for side, axis, grid in (("vertical", "y", (0, 1, "ns")), ("horizontal", "x", (1, 0, "ew"))):
            scroll = ttk.Scrollbar(table, orient=side, command=getattr(self.tree, axis + "view"))
            self.tree.configure(**{axis + "scrollcommand": scroll.set})
            scroll.grid(row=grid[0], column=grid[1], sticky=grid[2])
        self.empty = tk.Label(self.tree, bg=CARD, fg=MUTED, font=(FONT, 12),
                              text="暂无审批记录" if history else "当前没有待审批请求")
        self.tree.bind("<<TreeviewSelect>>", self._show_details)
        if not history:
            self.tree.bind("<Double-1>", self._double_click)
            self.tree.bind("<Return>", lambda _: self._act(self.review))
        reader = ttk.Frame(self.split, padding=(4, 10, 4, 0))
        self.split.add(reader, minsize=110, stretch="always")
        head = ttk.Frame(reader)
        head.pack(fill="x", pady=(0, 7))
        self.title = ttk.Label(head, text="申请详情", font=(FONT, 12, "bold"))
        self.title.pack(side="left")
        self.badge = tk.Label(head, font=(FONT, 9, "bold"), padx=7, pady=2, bd=0)
        self.primary = ttk.Button(head, text="审查申请", style="Accent.TButton",
                                  command=lambda: self._act(self.review))
        self.secondary = ttk.Button(head, text="删除历史记录" if history else "驳回申请",
                                    style="Danger.TButton",
                                    command=lambda: self._act(self.remove if history else self.reject))
        self.secondary.pack(side="right")
        if not history:
            self.primary.pack(side="right", padx=6)
        box = ttk.Frame(reader)
        box.pack(fill="both", expand=True)
        self.details = tk.Text(box, wrap="char", height=6, width=1, padx=12, pady=6, bg="#f4f8f7",
                               fg=TEXT, relief="flat", font=(FONT, 11), spacing2=3,
                               highlightthickness=1, highlightcolor=TEAL, highlightbackground=LINE)
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.details.yview)
        scroll.pack(side="right", fill="y")
        self.details.configure(yscrollcommand=scroll.set)
        self.details.pack(side="left", fill="both", expand=True)
        self.details.tag_configure("label", font=(FONT, 9, "bold"), foreground=TEAL, spacing3=3)
        self.details.tag_configure("auto", font=(FONT, 10, "bold"), foreground="#805316", spacing3=3)
        self.details.tag_configure("meta", font=(FONT, 9), foreground=MUTED)
        self.update_rows([])

    def selected_row(self):
        ids = self.tree.selection()
        return self.rows.get(ids[0]) if ids else None

    def _act(self, action):
        row = self.selected_row()
        if row:
            action(row)

    def _double_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell":
            self._act(self.review)

    def update_rows(self, rows):
        fresh = {str(r["request_id"]): r for r in rows if r.get("request_id")}
        self.count.configure(text=("共 %d 条申请记录" if self.history else "%d 条申请等待处理") % len(fresh))
        if fresh != self.rows or list(fresh) != list(self.rows):
            selected = self.tree.selection()
            for iid in self.rows.keys() - fresh.keys():
                self.tree.delete(iid)
            for index, (iid, r) in enumerate(fresh.items()):
                label = status_label(r)
                vals = [r.get("builder_id"), " ".join(str(r.get("reason") or "—").splitlines())]
                if self.history:
                    vals.append(display_time(r.get("decided_at") or r.get("superseded_at") or ""))
                vals.extend((display_time(r.get("requested_at") or ""), TYPES.get(r.get("request_type"), r.get("request_type") or "—"),
                             r.get("candidate") or "—", r.get("platform") or "—"))
                tags = ("alternate",) if index % 2 else ()
                appearance = dict(values=vals, tags=tags, text=label, image=self.dots.get(label, self.dots["unknown"]))
                if self.tree.exists(iid):
                    self.tree.item(iid, **appearance)
                    self.tree.move(iid, "", index)
                else:
                    self.tree.insert("", index, iid=iid, **appearance)
            self.rows = fresh
            if fresh and (not selected or selected[0] not in fresh):
                first = next(iter(fresh))
                self.tree.selection_set(first)
                self.tree.focus(first)
        if fresh:
            self.empty.place_forget()
        else:
            self.empty.place(relx=.5, rely=.56, anchor="center")
        self._show_details()

    def _show_details(self, _event=None):
        row = self.selected_row()
        pending = bool(row and row.get("status") == "pending")
        self.primary.state(["!disabled"] if pending else ["disabled"])
        can_change = bool(row and (not pending if self.history else pending))
        self.secondary.state(["!disabled"] if can_change else ["disabled"])
        diagnostic = self.auto_check(row) if pending else None
        if (row, diagnostic) == getattr(self, "_rendered", object()):
            return
        self._rendered = (row, diagnostic)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.badge.pack_forget()
        if row:
            label = status_label(row)
            fg, bg = STATUS_COLORS.get(label, (MUTED, SOFT))
            self.badge.configure(text=label, bg=bg, fg=fg)
            self.badge.pack(side="left", padx=10)
            if diagnostic:
                heading, explanation = diagnostic
                self.details.insert("end", heading + "\n", "auto")
                self.details.insert("end", explanation + "\n\n")
            self.details.insert("end", "申请原因\n", "label")
            self.details.insert("end", str(row.get("reason") or "申请人未填写原因。"))
            note = row.get("decision_note") or row.get("note") or ENDED.get(row.get("status"))
            if note:
                self.details.insert("end", "\n\n处理说明\n", "label")
                self.details.insert("end", str(note))
            meta = [("Builder", row.get("builder_id")), ("候选文件", row.get("candidate")),
                    ("来源", " / ".join(str(row[k]) for k in ("platform", "session_title", "session_id") if row.get(k))),
                    ("申请时间", row.get("requested_at")), ("处理时间", row.get("decided_at") or row.get("superseded_at")),
                    ("处理人", row.get("decided_by")), ("请求 ID", row.get("request_id"))]
            self.details.insert("end", "\n\n" + "\n".join(f"{k}   {v}" for k, v in meta if v), "meta")
        else:
            self.details.insert("end", "选择一条申请，即可查看完整原因和来源。", "meta")
        self.details.configure(state="disabled")
