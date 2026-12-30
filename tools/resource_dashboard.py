"""Live local scheduling controls. Sampling and policy I/O stay off Tk's thread."""

from __future__ import annotations

import time
import tkinter as tk
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from tkinter import font as tkfont, ttk

from approver_theme import ACCENT, BG, CARD, FONT, LINE, MUTED, SOFT, TEXT


FIELDS = {
    "max_parallel": ("最大并发数", int, 1, 64),
    "cores_per_job": ("默认核数", int, 1, 4096),
    "cpu_limit_percent": ("CPU 阈值 %", int, 10, 100),
    "reserve_memory_gb": ("系统保留 GiB", float, 0, 65536),
    "job_memory_gb": ("每项内存 GiB", float, 0.5, 65536),
}
STATES = {"running": "运行中", "waiting": "等待中", "uncertain": "待核实"}
BLUE = "#067987"
WARN = "#98550a"
ERROR = "#ae324b"
PRESSURE_LEVELS = {
    "normal": ("正常", ACCENT),
    "watch": ("预警", WARN),
    "critical": ("紧急", ERROR),
    "recovering": ("恢复观察", WARN),
}


def _request(changes):
    from aedt_guard.resources import resource_status, update_policy

    return resource_status() if changes is None else update_policy(changes)


def _clear_ai_hold(hold_id):
    from aedt_guard.resources import clear_ai_hold

    return clear_ai_hold(hold_id)


def _number(key, value):
    title, kind, low, high = FIELDS[key]
    try:
        number = kind(value)
        if low <= number <= high:
            return number
    except ValueError:
        pass
    unit = "整数" if kind is int else "数值"
    raise ValueError(f"{title} 请输入 {low} 至 {high} 之间的{unit}。")


def _label(parent, text="", color=TEXT, size=10, weight="normal", **kw):
    return tk.Label(parent, text=text, font=(FONT, size, weight), bg=CARD, fg=color,
                    anchor="w", justify="left", bd=0, **kw)


class Trend(tk.Canvas):
    """One minute of real samples. Do not bridge gaps when the page was hidden."""

    def __init__(self, parent, color, shade):
        super().__init__(parent, height=35, width=1, highlightthickness=0, bg=CARD)
        self.color, self.shade = color, shade
        self.samples = deque()
        self.bind("<Configure>", self.draw)

    def sample(self, fraction):
        now = time.monotonic()
        if fraction is None or (self.samples and now - self.samples[-1][0] > 6):
            self.samples.clear()
        if fraction is not None:
            self.samples.append((now, max(0, min(1, fraction))))
        while self.samples and self.samples[0][0] < now - 60:
            self.samples.popleft()
        self.draw()

    def draw(self, _event=None):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        self.create_line(0, h - 1, w, h - 1, fill=LINE)
        if not self.samples or w < 10:
            return
        now = self.samples[-1][0]
        points = [(4 + (w - 8) * (1 - (now - t) / 60), 4 + (h - 8) * (1 - v))
                  for t, v in self.samples]
        x, y = points[-1]
        if len(points) > 1:
            self.create_polygon((points[0][0], h), *points, (x, h), fill=self.shade)
            self.create_line(*points, fill=self.color, width=2)
        self.create_oval(x - 3, y - 3, x + 3, y + 3, fill=self.color, outline="")


class ResourcePane(ttk.Frame):
    def __init__(self, parent, update_heading):
        super().__init__(parent, style="Bg.TFrame")
        self.summary = "正在读取本机资源"
        self.update_heading = update_heading
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="approver-resources")
        self._future = self._timer = None
        self._active = self._saving = self._ready = False
        self._clearing_hold = False
        self._hold_id = None
        self._baseline = {}
        self._validation = ""
        self._compact = None
        self.controls, self.inputs = [], {}

        # On smaller displays let the entire page scroll, including the settings.
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, width=1, height=1)
        self.scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(fill="both", expand=True, side="left")
        self.body = tk.Frame(self.canvas, bg=BG)
        self.window = self.canvas.create_window(0, 0, anchor="nw", window=self.body)
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(3, weight=1)
        self._metrics()
        self._protection()
        self._settings()
        self._queue()
        self._buttons()
        self.canvas.bind("<Configure>", self._layout)
        self.body.bind("<Configure>", self._layout)
        self.winfo_toplevel().bind("<MouseWheel>", self._wheel, add="+")

    def _layout(self, _event=None):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width < 100:
            return
        compact = width < max(705, self.winfo_fpixels("390p"))
        if compact != self._compact:
            self._compact = compact
            for badge in self.periods:
                badge.configure(text="" if compact else "近 60 秒")
            for value in self.values:
                value.configure(font=(FONT, 15 if compact else 20, "bold"))
            self.counts.configure(font=(FONT, 9 if compact else 10, "bold"))
        for label in (self.message, self.note, self.pressure, self.forecast, self.candidate, self.events):
            label.configure(wraplength=width - 48)
        self.hold_text.configure(wraplength=max(150, width - self.release.winfo_reqwidth() - 56))
        size = max(height, self.body.winfo_reqheight())
        self.canvas.itemconfigure(self.window, width=width, height=0 if size > height else height)
        self.canvas.configure(scrollregion=(0, 0, width, size))
        if size > height:
            self.scroll.pack(side="right", fill="y")
        else:
            self.scroll.pack_forget()

    def _wheel(self, event):
        if self.winfo_ismapped() and event.widget != self.tree:
            self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def _metrics(self):
        row = tk.Frame(self.body, bg=BG)
        row.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        self.values, self.details, self.trends, self.periods = [], [], [], []
        for i, (title, color) in enumerate((("CPU 使用率", ACCENT), ("可用内存", BLUE), ("可再接收", TEXT))):
            row.columnconfigure(i, weight=1, uniform="metrics")
            card = ttk.Frame(row, style="Card.TFrame", padding=(15, 12))
            card.grid(row=0, column=i, sticky="nsew", padx=((0, 7), (3, 3), (7, 0))[i])
            card.columnconfigure(0, weight=1)
            _label(card, title, TEXT, 10, "bold").grid(row=0, column=0, sticky="w")
            badge = _label(card, "近 60 秒", MUTED, 9)
            badge.grid(row=0, column=1, sticky="e")
            value = _label(card, "—", color, 20, "bold")
            value.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
            detail = _label(card, "—", MUTED, 9)
            detail.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self.values.append(value)
            self.details.append(detail)
            if i < 2:
                self.periods.append(badge)
                chart = Trend(card, color, ("#daf4e9", "#d9f3f6")[i])
                chart.grid(row=2, column=0, columnspan=2, sticky="ew")
                self.trends.append(chart)
            else:
                self.mode = badge
                self.mode.configure(text="—", padx=6, bg=SOFT)
                self.counts = _label(card, "—", ACCENT, 10, "bold")
                self.counts.grid(row=2, column=0, columnspan=2, sticky="w")
                card.rowconfigure(2, weight=1)

    def _protection(self):
        self.protection = ttk.Frame(self.body, style="Card.TFrame", padding=(15, 10))
        self.protection.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        self.protection.grid_remove()
        self.protection.columnconfigure(0, weight=1)
        self.pressure = _label(self.protection, size=10, weight="bold")
        self.forecast = _label(self.protection, color=MUTED, size=9)
        self.candidate = _label(self.protection, color=WARN, size=9)
        for i, label in enumerate((self.pressure, self.forecast, self.candidate)):
            label.grid(row=i, column=0, columnspan=2, sticky="ew", pady=2)
        self.hold_text = _label(self.protection, color=WARN, size=10, weight="bold")
        self.hold_text.grid(row=3, column=0, sticky="ew", pady=4)
        self.release = ttk.Button(self.protection, text="仅解除 AI 暂停", style="Ghost.TButton",
                                  command=self._release_hold)
        self.release.grid(row=3, column=1, sticky="e", padx=(8, 0))

        self.history = ttk.Frame(self.body, style="Card.TFrame", padding=(15, 10))
        self.history.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        self.history.grid_remove()
        _label(self.history, "最近事件", TEXT, 10, "bold").pack(fill="x")
        self.events = _label(self.history, color=MUTED, size=9)
        self.events.pack(fill="x", pady=(4, 0))

    def _show_protection(self, status):
        memory = status.get("memory_pressure")
        hold = status.get("ai_hold")
        candidate = status.get("eligible_stop")
        self._hold_id = hold.get("id") if hold else None
        if memory:
            level, color = PRESSURE_LEVELS.get(memory["level"], ("未知", WARN))
            title = [f"内存保护  ·  {level}"]
            if memory["blocked"]:
                title.append("暂停接收新任务")
            seconds = ceil(memory["stable_seconds_remaining"])
            if seconds > 0:
                title.append(f"仍需稳定 {seconds} 秒")
            if memory["reason"]:
                title.append(memory["reason"])
            self.pressure.configure(text="  ·  ".join(title), fg=color)
            commit = memory.get("commit_available_gb")
            margin = f"{commit:.1f} GiB" if commit is not None else "未知"
            critical = memory.get("critical_gb")
            self.forecast.configure(text=(
                f'有效可用 {memory["effective_available_gb"]:.1f} GiB  ·  '
                f'下降 {memory["drop_gb_s"]:.2f} GiB/s  ·  '
                f'预计 5 秒后可用 {memory["projected_available_gb"]:.1f} GiB  ·  '
                f'保留 {memory["reserve_gb"]:g} GiB  ·  提交余量 {margin}')
                + (f'  ·  危险线 {critical:.1f} GiB' if critical is not None else ""))
        if candidate:
            label = candidate.get("label") or candidate["ticket"]
            self.candidate.configure(text=f"可请求安全停算  ·  {label}（需 AI 明确发起，尚未执行）")
        elif status.get("stop_reason"):
            self.candidate.configure(text=status["stop_reason"])
        if hold:
            seconds = max(0, ceil(hold["remaining_s"]))
            self.hold_text.configure(text=f'AI 临时暂停  ·  剩余 {seconds} 秒  ·  {hold["reason"]}')
        for widget, visible in ((self.pressure, memory), (self.forecast, memory),
                                (self.candidate, candidate or status.get("stop_reason")), (self.hold_text, hold),
                                (self.release, hold), (self.protection, memory or hold or candidate)):
            if visible:
                widget.grid()
            else:
                widget.grid_remove()

        events = status.get("events")
        if events:
            lines = []
            for event in reversed(events[-3:]):
                stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(event["at"]))
                lines.append(f'{stamp}    {event["message"] or event["action"]}')
            self.events.configure(text="\n".join(lines))
            self.history.grid()
        else:
            self.events.configure(text="")
            self.history.grid_remove()

    def _settings(self):
        settings = ttk.Frame(self.body, style="Card.TFrame", padding=(15, 12))
        settings.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        settings.bind("<Configure>", self._layout)
        top = ttk.Frame(settings)
        top.pack(fill="x")
        _label(top, "调度策略", TEXT, 12, "bold").pack(side="left", padx=(0, 14))
        for key, text in (("enabled", "  允许并发"), ("paused", "  暂停新任务")):
            var = self.inputs[key] = tk.BooleanVar(self)
            toggle = ttk.Checkbutton(top, text=text, variable=var, cursor="hand2")
            toggle.pack(side="left", padx=(0, 9))
            self.controls.append(toggle)
        self.apply = ttk.Button(top, text="应用设置", style="Accent.TButton", command=self._apply)
        self.apply.pack(side="right")
        self.reset = ttk.Button(top, text="撤销", style="Ghost.TButton", command=self._reset)
        self.reset.pack(side="right", padx=6)

        fields = ttk.Frame(settings)
        fields.pack(fill="x", pady=(10, 7))
        for i, (key, (label, *_)) in enumerate(FIELDS.items()):
            fields.columnconfigure(i, weight=1, uniform="inputs")
            padx = (0, 10 if i < len(FIELDS) - 1 else 0)
            _label(fields, label, MUTED, 9).grid(row=0, column=i, sticky="w", padx=padx)
            var = self.inputs[key] = tk.StringVar(self)
            entry = ttk.Entry(fields, width=5, textvariable=var)
            entry.grid(row=1, column=i, sticky="ew", pady=(4, 0), padx=padx)
            self.controls.append(entry)
        self.note = _label(settings, "关闭并发后串行运行。已启动的任务不受影响。并发需要独立的 AEDT 会话和足够许可。"
                           "每项内存为估算值。", MUTED, 9)
        self.note.pack(fill="x")
        self.message = _label(settings, "正在读取本机资源…", ACCENT, 10, "bold")
        self.message.pack(fill="x", pady=(7, 0))
        for var in self.inputs.values():
            var.trace_add("write", self._buttons)

    def _queue(self):
        card = ttk.Frame(self.body, style="Card.TFrame", padding=(15, 12))
        card.grid(row=3, column=0, sticky="nsew")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)
        _label(card, "仿真队列", TEXT, 12, "bold").grid(row=0, column=0, sticky="w", pady=(0, 10))
        self.reserved = _label(card, "", MUTED, 9)
        self.reserved.grid(row=0, column=0, sticky="e", pady=(0, 10))
        columns = (("state", "状态", 86), ("label", "任务", 140), ("pid", "AEDT PID", 115),
                   ("cores", "核数", 64), ("memory", "预估 GiB", 105), ("duration", "时长", 116))
        self.tree = tree = ttk.Treeview(card, columns=[c[0] for c in columns], show="headings", height=3)
        heading = tkfont.Font(root=tree, family=FONT, size=9, weight="bold")
        body = tkfont.Font(root=tree, family=FONT, size=10)
        examples = {"state": "待核实", "pid": "123456", "cores": "4096",
                    "memory": "65536", "duration": "100:00:00"}
        for key, title, width in columns:
            width = max(width, heading.measure(title) + 22, body.measure(examples.get(key, "")) + 18)
            anchor = "w" if key == "label" else "center"
            tree.heading(key, text=title, anchor=anchor)
            tree.column(key, anchor=anchor, width=width, minwidth=width, stretch=key == "label")
        for key, color in (("running", ACCENT), ("waiting", BLUE), ("uncertain", WARN)):
            tree.tag_configure(key, foreground=color)
        vertical = ttk.Scrollbar(card, command=tree.yview)
        horizontal = ttk.Scrollbar(card, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=1, column=0, sticky="nsew")
        vertical.grid(row=1, column=1, sticky="ns")
        horizontal.grid(row=2, column=0, sticky="ew")
        self.queue_hint = _label(card, "", MUTED, 9, wraplength=500)
        self.queue_hint.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self._rows = {}
        tree.bind("<<TreeviewSelect>>", self._describe_job)
        tree.bind("<Configure>", lambda e: self.queue_hint.configure(wraplength=max(200, e.width - 16)))
        self.empty = _label(tree, "正在读取队列…", MUTED)
        self.empty.place(relx=0.5, rely=0.6, anchor="center")

    def _describe_job(self, _event=None):
        selected = self.tree.selection()
        job = self._rows.get(selected[0]) if selected else None
        if not job:
            job = next((row for row in self._rows.values() if row.get("wait_reason")), None)
        if job:
            reason = job.get("wait_reason") or job.get("stop_unavailable") or ("无法确认结束，保留配额" if job["state"] == "uncertain"
                                                else "已预留资源")
            self.queue_hint.configure(text=f'{job["label"] or job["id"]}  ·  {reason}',
                                      fg=ACCENT if job["state"] == "running" else WARN)
        else:
            self.queue_hint.configure(text="选中任务查看详情" if self._rows else "", fg=MUTED)

    def _jobs(self, jobs, empty="暂无运行或等待的任务"):
        tree = self.tree
        self._rows = {job["id"]: job for job in jobs}
        keep = set()
        for i, job in enumerate(jobs):
            key, state = job["id"], job["state"]
            keep.add(key)
            minutes, sec = divmod(int(job["elapsed_s"]), 60)
            hours, minutes = divmod(minutes, 60)
            values = (STATES.get(state, "待核实"), job["label"] or key, job["pid"] or "—", job["cores"],
                      f'{job["memory_gb"]:g}', f"{hours:02}:{minutes:02}:{sec:02}")
            if tree.exists(key):
                tree.item(key, values=values, tags=(state,))
                tree.move(key, "", i)
            else:
                tree.insert("", i, iid=key, values=values, tags=(state,))
        for key in set(tree.get_children()) - keep:
            tree.delete(key)
        self._describe_job()
        if jobs:
            self.empty.place_forget()
        else:
            self.empty.configure(text=empty)
            self.empty.place(relx=0.5, rely=0.6, anchor="center")

    def _buttons(self, *edited):
        if edited and self._ready:
            self._validation = ""
        dirty = any(self.inputs[k].get() != v for k, v in self._baseline.items())
        editable = self._ready and not (self._saving or self._clearing_hold)
        for control in self.controls:
            control.state(["!disabled" if editable else "disabled"])
        for button in (self.apply, self.reset):
            button.state(["!disabled" if editable and dirty else "disabled"])
        self.release.state(["!disabled" if editable and self._hold_id else "disabled"])
        if editable:
            if dirty and self._validation:
                self.message.configure(text=self._validation, fg=ERROR)
            else:
                self.message.configure(text=("设置尚未应用  ·  " if dirty else "") + self.reason,
                                       fg=WARN if dirty else self.reason_color)

    def _reset(self):
        for key, value in self._baseline.items():
            self.inputs[key].set(value)

    def _release_hold(self):
        if self._ready and not (self._saving or self._clearing_hold) and self._hold_id:
            self.message.configure(text="正在解除本次 AI 临时暂停…", fg=BLUE)
            self._submit(None, hold_id=self._hold_id)

    def _apply(self):
        changes = {}
        try:
            for key, var in self.inputs.items():
                value = var.get()
                if value != self._baseline[key]:
                    changes[key] = _number(key, value) if key in FIELDS else value
        except ValueError as error:
            self._validation = str(error)
            self._buttons()
            return
        if changes:
            self._validation = ""
            self.message.configure(text="正在应用设置…", fg=BLUE)
            self._submit(changes)

    def _show(self, status):
        policy = status["policy"]
        cpu = status["cpu_percent"]
        available, total = status["available_memory_gb"], status["total_memory_gb"]
        self.values[0].configure(text=f"{cpu:.1f} %", fg=WARN if cpu >= policy["cpu_limit_percent"] else ACCENT)
        self.details[0].configure(text=f'{status["physical_cores"]} 物理核  ·  {status["logical_cores"]} 线程')
        self.trends[0].sample(cpu / 100)
        memory = status.get("memory_pressure") or {}
        color = WARN if available <= policy["reserve_memory_gb"] else BLUE
        if memory.get("level") in ("watch", "recovering", "critical"):
            color = PRESSURE_LEVELS[memory["level"]][1]
        self.values[1].configure(text=f"{available:.1f} GiB", fg=color)
        self.details[1].configure(text=f"总内存 {total:.1f} GiB")
        self.trends[1].sample(available / total)
        paused = policy["paused"] or memory.get("blocked") or bool(status.get("ai_hold"))
        if policy["paused"]:
            mode = "已暂停"
        elif memory.get("blocked"):
            mode = "保护中"
        elif status.get("ai_hold"):
            mode = "AI 暂停"
        else:
            mode = "并发" if policy["enabled"] else "串行"
        self.mode.configure(text=mode, fg=WARN if paused else ACCENT, bg="#fff1d6" if paused else SOFT)
        self.values[2].configure(text=f'{status["available_slots"]} 项')
        uncertain = sum(job["state"] == "uncertain" for job in status["jobs"])
        self.counts.configure(text=f'运行 {status["running"] - uncertain}   ·   等待 {status["waiting"]}')
        self.details[2].configure(text=f"{uncertain} 项待核实，仍保留预算" if uncertain else "按默认任务估算",
                                  fg=WARN if uncertain else MUTED)
        self.reserved.configure(text=f'已预留 {status["reserved_cores"]} 核  ·  '
                                     f'预估内存 {status["reserved_memory_gb"]:g} GiB')
        self._jobs(status["jobs"])
        self._show_protection(status)

        # Only applying policy should replace drafts. Releasing an AI hold is independent.
        self._ready = False
        for key, var in self.inputs.items():
            value = policy[key]
            if key in FIELDS:
                value = str(value)
            if self._saving or key not in self._baseline or var.get() == self._baseline[key]:
                if var.get() != value:
                    var.set(value)
            self._baseline[key] = value
        self._ready = True
        self.reason = status["reason"]
        self.reason_color = WARN if uncertain or not status["available_slots"] else ACCENT
        self.summary = time.strftime("%H:%M:%S 更新  ·  每 2 秒刷新")

    def _unavailable(self, error):
        self._ready = False
        self.summary = "资源状态不可用，正在重试"
        for label in (*self.values, *self.details, self.counts, self.mode):
            label.configure(text="—")
        for trend in self.trends:
            trend.sample(None)
        self.reserved.configure(text="")
        self._jobs([], "队列状态不可用")
        self._show_protection({})
        action = "无法确认设置是否生效" if self._saving else "无法读取资源状态"
        if self._clearing_hold:
            action = "无法确认 AI 临时暂停是否解除"
        self.message.configure(text=f"{action}。{error}", fg=ERROR)

    def set_active(self, active):
        self._active = active
        if active:
            self.refresh()
        elif self._timer:
            self.after_cancel(self._timer)
            self._timer = None

    def refresh(self):
        if self._active and self._future is None:
            self._submit(None)

    def _submit(self, changes, *, hold_id=None):
        # A write may supersede a pending sample. A single worker serializes both.
        if self._timer:
            self.after_cancel(self._timer)
            self._timer = None
        if self._future is not None:
            self.after_cancel(self._poll)
        self._clearing_hold = hold_id is not None
        self._saving = changes is not None
        if self._saving or self._clearing_hold:
            self._buttons()
        if self._clearing_hold:
            self._future = self._pool.submit(_clear_ai_hold, hold_id)
        else:
            self._future = self._pool.submit(_request, changes)
        self._start = time.monotonic()
        self._timed_out = False
        self._poll = self.after(75, self._collect)

    def _collect(self):
        if not self._future.done():
            if time.monotonic() - self._start > 6 and not self._timed_out:
                self._timed_out = True
                self._unavailable("等待资源服务响应。")
                self._buttons()
                self.update_heading()
            self._poll = self.after(75, self._collect)
            return
        try:
            self._show(self._future.result())
        except Exception as exc:  # A bad sample or failed write must not stop subsequent polls.
            if self._saving and self._ready and isinstance(exc, ValueError):
                self._validation = str(exc)
            else:
                self._unavailable(str(exc) or type(exc).__name__)
        self._saving = self._clearing_hold = False
        self._future = None
        self._buttons()
        self.update_heading()
        if self._active:
            elapsed = time.monotonic() - self._start
            self._timer = self.after(max(500, round((2 - elapsed) * 1000)), self.refresh)

    def close(self):
        self.set_active(False)
        if self._future is not None:
            self.after_cancel(self._poll)
        self._pool.shutdown(wait=False)
