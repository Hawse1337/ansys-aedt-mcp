"""Review recorded Builder events without changing any solver or project state."""

from __future__ import annotations

import os
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from approver_theme import ACCENT, CARD, FONT, MUTED
from optimization_view import gate_for_campaign, gate_label, is_optimizer_run, read_recent, remove_runs
from selection_actions import SelectionActions


class RunsDialog(tk.Toplevel):
    columns = (
        ("time", "记录时间 · UTC", 166),
        ("source", "来源", 100),
        ("campaign", "Campaign", 180),
        ("builder", "Builder", 152),
        ("candidate", "候选 / 运行", 204),
        ("status", "记录时状态", 122),
        ("gate", "完成门槛", 102),
    )

    def __init__(self, parent, on_refresh):
        super().__init__(parent)
        self.on_refresh = on_refresh
        self.title("优化运行")
        self.configure(bg=CARD)
        self.transient(parent)
        w, h = min(1120, self.winfo_screenwidth() - 50), min(600, self.winfo_screenheight() - 110)
        self.geometry(f"{w}x{h}")
        self.minsize(min(700, w), min(380, h))
        self.rows = {}
        self.source = {}
        self.gates = {}
        header = ttk.Frame(self)
        header.pack(fill="x", padx=20, pady=(16, 8))
        ttk.Label(header, text="优化运行", font=(FONT, 16, "bold")).pack(side="left")
        self.count = ttk.Label(header, foreground=ACCENT)
        self.count.pack(side="left", padx=14)
        ttk.Button(header, text="刷新", style="Secondary.TButton", command=self.refresh).pack(side="right")
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=20, pady=(4, 12))
        ttk.Label(toolbar, text="搜索", foreground=MUTED).pack(side="left", padx=(0, 8))
        self.query = tk.StringVar(master=self)
        self.search = ttk.Entry(toolbar, textvariable=self.query, width=12)
        self.search.pack(side="left", fill="x", expand=True)
        self.clear = ttk.Button(toolbar, text="清空", style="Ghost.TButton", command=lambda: self.query.set(""))
        self.clear.pack(side="left", padx=(3, 10))
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", padx=20, pady=14)
        ttk.Button(footer, text="关闭", command=self.destroy).pack(side="right")
        self.open_button = ttk.Button(footer, text="打开所在目录", command=self.open_selected)
        self.open_button.pack(side="right", padx=8)
        self.note = ttk.Label(
            footer, foreground=MUTED, text="删除只影响本账号的列表。运行任务、原始日志和仿真文件均会保留。"
        )
        self.note.pack(side="left", fill="x", expand=True)
        self.note.bind("<Configure>", lambda e: self.note.configure(wraplength=max(180, e.width - 6)))
        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, padx=20)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree = tree = ttk.Treeview(
            table, columns=[k for k, _, _ in self.columns], show="headings", selectmode="extended"
        )
        tree.grid(row=0, column=0, sticky="nsew")
        tree.tag_configure("alternate", background="#f7fbfa")
        for key, title, width in self.columns:
            tree.heading(key, text=title, anchor="w")
            tree.column(key, width=width, minwidth=width, anchor="w", stretch=key in {"campaign", "candidate"})
        for axis, side, row, col, stick in (("x", "horizontal", 1, 0, "ew"), ("y", "vertical", 0, 1, "ns")):
            bar = ttk.Scrollbar(table, orient=side, command=getattr(tree, axis + "view"))
            tree.configure(**{axis + "scrollcommand": bar.set})
            bar.grid(row=row, column=col, sticky=stick)
        self.empty = ttk.Label(tree, text="暂无运行记录", foreground=MUTED, font=(FONT, 11))
        self.actions = SelectionActions(toolbar, tree, lambda: self.rows, self.delete)
        self.actions.pack(side="right")
        tree.bind("<<TreeviewSelect>>", self.sync)
        tree.bind("<Double-1>", self.open_selected)
        self.query.trace_add("write", lambda *_: self.render())
        self.bind("<Control-f>", self.focus_search)
        self.bind("<F5>", lambda _: self.refresh())
        self.bind("<Escape>", lambda _: self.query.set("") if self.query.get() else self.destroy())
        self.search.bind("<Return>", lambda _: tree.focus_set())
        self.refresh()
        self.grab_set()
        tree.focus_set()

    def focus_search(self, _event):
        self.search.focus_set()
        self.search.selection_range(0, "end")
        return "break"

    def refresh(self):
        try:
            events = read_recent(None)
        except (OSError, ValueError) as exc:
            messagebox.showerror("运行记录读取失败", str(exc), parent=self)
            return
        self.source = {row["_view_id"]: row for row in events}
        self.gates.clear()
        self.render()
        self.on_refresh()

    def render(self):
        terms = self.query.get().casefold().split()
        selected, focus = self.tree.selection(), self.tree.focus()
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for key, row in self.source.items():
            aster = is_optimizer_run(row)
            values = (
                str(row.get("at_utc") or "").replace("T", " ").removesuffix("+00:00").removesuffix("Z"),
                "Aster" if aster else "manual",
                row.get("campaign_id") or "—",
                row.get("builder_id") or "—",
                row.get("candidate_id") or row.get("run_id") or "—",
                row.get("status") or "—",
            )
            gate = "—"
            if aster and row.get("campaign_dir"):
                path = str(row["campaign_dir"])
                campaign = str(row.get("campaign_id") or "")
                cache_key = (path, campaign)
                if cache_key not in self.gates:
                    self.gates[cache_key] = gate_label(gate_for_campaign(path, campaign_id=campaign))
                gate = self.gates[cache_key]
            if terms:
                text = " ".join(map(str, (*values, gate, row.get("run_id") or ""))).casefold()
                if not all(term in text for term in terms):
                    continue
            tags = ("alternate",) if len(self.rows) % 2 else ()
            self.rows[key] = row
            self.tree.insert("", "end", iid=key, values=(*values, gate), tags=tags)
        keep = [key for key in selected if key in self.rows]
        if keep:
            self.tree.selection_set(*keep)
            self.tree.focus(focus if focus in keep else keep[0])
        if self.rows:
            self.empty.place_forget()
        else:
            self.empty.configure(text="没有匹配的运行记录" if self.query.get() else "暂无运行记录")
            self.empty.place(relx=0.5, rely=0.54, anchor="center")
        self.sync()

    def sync(self, _event=None):
        self.actions.sync()
        n = len(self.tree.selection())
        total = len(self.rows)
        aster = sum(is_optimizer_run(row) for row in self.rows.values())
        self.count.configure(text=f"已选 {n} / {total} 条    ·    Aster {aster}    手动 {total - aster}")
        self.open_button.state(["!disabled"] if n == 1 else ["disabled"])
        self.clear.state(["!disabled"] if self.query.get() else ["disabled"])

    def delete(self, rows):
        if not messagebox.askyesno(
            "删除运行记录",
            f"从本账号的优化运行列表中删除所选的 {len(rows)} 条记录？\n\n"
            "不会停止正在运行的任务，也不会删除工程、仿真结果或原始日志。",
            icon="warning",
            default="no",
            parent=self,
        ):
            return
        try:
            remove_runs(rows)
        except (OSError, ValueError) as exc:
            messagebox.showerror("删除运行记录失败", str(exc), parent=self)
        self.refresh()

    def open_selected(self, event=None):
        if event is not None and not self.tree.identify_row(event.y):
            return
        selected = self.actions.selection()
        if len(selected) != 1:
            return
        row = selected[0]
        target = row.get("campaign_dir") or row.get("outdir")
        if target and Path(target).is_dir():
            os.startfile(target)
        else:
            messagebox.showinfo("打开所在目录", "这条记录没有可打开的目录。", parent=self)
