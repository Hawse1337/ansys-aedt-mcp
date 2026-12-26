"""Light workspace and dark navigation for the native Windows operator UI."""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import font as tkfont, ttk

FONT = "Microsoft YaHei UI"
SYMBOL = "Segoe MDL2 Assets"
BG = "#f0f6f4"
CARD = "#ffffff"
NAVY = "#0c302d"
TEXT = "#163731"
MUTED = "#58736f"
LINE = "#d8e6e1"
SOFT = "#eaf4f1"
ACCENT = "#087b62"
HOVER = "#05634f"
STATUS_COLORS = {
    "未审批": ("#9b5b08", "#fff1d6"),
    "手动通过": ("#097359", "#d9f6ec"),
    "自动通过": ("#076c7a", "#d8f3f5"),
    "驳回": ("#b6304c", "#ffe6eb"),
}


def _tile(root, fill, border, outer, radius=8, width=None, height=None, mark=False):
    """Small antialiased, stretchable ttk image. No runtime graphics libraries."""
    # Tk tiles the centre for each paint. A tiny centre is prohibitively
    # expensive for large panes on Windows, especially on remote desktops.
    core = 140 if radius >= 12 else 34
    w, h = width or 2 * radius + core, height or 2 * radius + core
    image = tk.PhotoImage(master=root, width=w, height=h)
    colors = [tuple(bytes.fromhex(c[1:])) for c in (outer, border, fill, CARD)]
    rows = []
    for y in range(h):
        row = []
        for x in range(w):
            if not mark and radius <= x < w - radius and radius <= y < h - radius:
                row.append(fill)
                continue
            dx = max(0, abs(x + 0.5 - w / 2) - w / 2 + radius)
            dy = max(0, abs(y + 0.5 - h / 2) - h / 2 + radius)
            d = radius - math.hypot(dx, dy)
            alpha = max(0.0, min(1.0, d + 0.5))
            inner = max(0.0, min(1.0, d - 0.5))
            rgb = [round(a * (1 - alpha) + b * (alpha - inner) + c * inner) for a, b, c in zip(*colors[:3])]
            if mark:
                u, v = (x + 0.5) / w, (y + 0.5) / h

                # Distance to the two strokes of a tick, with round end caps.
                def distance(x1, y1, x2, y2):
                    a, b = x2 - x1, y2 - y1
                    t = min(1, max(0, ((u - x1) * a + (v - y1) * b) / (a * a + b * b)))
                    return math.hypot(u - x1 - t * a, v - y1 - t * b)

                diff = min(distance(0.235, 0.51, 0.425, 0.70), distance(0.425, 0.70, 0.78, 0.32))
                weight = max(0, min(1, (0.066 - diff) * w + 0.5))
                rgb = [round(i * (1 - weight) + 255 * weight) for i in rgb]
            row.append("#%02x%02x%02x" % tuple(rgb))
        rows.append("{" + " ".join(row) + "}")
    image.put(" ".join(rows))
    root._skin.append(image)
    return image


def _switch(root, size, selected, color):
    """Draw the checked state explicitly, independent of the OS checkbox glyph."""
    w, h = size * 2, size + 2
    image = tk.PhotoImage(master=root, width=w, height=h)
    colors = [tuple(bytes.fromhex(c[1:])) for c in (BG, color if selected else "#829e97", CARD)]

    def blend(a, b, am):
        amt = min(1.0, max(0.0, am + 0.5))
        return [round(x + (y - x) * amt) for x, y in zip(a, b)]

    r = h / 2
    center = w - r if selected else r
    rows = []
    for y in range(h):
        row = []
        for x in range(w):
            dx = max(0, abs(x + 0.5 - w / 2) - w / 2 + r)
            dy = y + 0.5 - r
            rgb = blend(colors[0], colors[1], r - math.hypot(dx, dy))
            u = x + 0.5 - center
            rgb = blend(rgb, colors[2], r - 2 - math.hypot(u, dy))
            if selected and -0.42 * r <= u <= 0.44 * r:
                v = abs(u + 0.09 * r)
                rgb = blend(rgb, colors[1], 0.12 * r - abs(dy + v - 0.22 * r))
            row.append("#%02x%02x%02x" % tuple(rgb))
        rows.append("{" + " ".join(row) + "}")
    image.put(" ".join(rows))
    root._skin.append(image)
    return image


def apply_modern_style(root):
    st = ttk.Style(root)
    st.theme_use("clam")
    root._skin = []
    st.configure(".", font=(FONT, 10), foreground=TEXT, background=CARD)
    st.configure("Muted.TLabel", foreground=MUTED)
    st.configure("Bg.TFrame", background=BG)
    st.configure("TLabelframe", bordercolor=LINE, relief="solid", borderwidth=1)
    st.configure("TLabelframe.Label", foreground=ACCENT, font=(FONT, 10, "bold"))
    st.layout("TNotebook", [("Notebook.client", {"sticky": "nswe"})])
    st.layout("TNotebook.Tab", [])
    st.configure(
        "TNotebook", background=BG, bordercolor=BG, darkcolor=BG, lightcolor=BG, borderwidth=0, tabmargins=0
    )

    # Use the notebook's selection and focus semantics, with our own rail.
    def tile(name, color, edge, outer, radius=8, **states):
        normal = _tile(root, color, edge, outer, radius)
        variants = [(key, _tile(root, bg, line, outer, radius)) for key, (bg, line) in states.items()]
        # A large source tile must not set the control's minimum height.
        st.element_create(
            name,
            "image",
            normal,
            *variants,
            border=radius + 1,
            sticky="nswe",
            width=radius * 2 + 3,
            height=radius * 2 + 3,
            padding=0,
        )

    tile("Card.surface", CARD, LINE, BG, radius=12)
    st.layout("Card.TFrame", [("Card.surface", {"sticky": "nswe"})])
    tile("Search.surface", "#f6faf9", LINE, CARD)
    st.layout("Search.TFrame", [("Search.surface", {"sticky": "nswe"})])
    tile("SearchOn.surface", CARD, ACCENT, CARD)
    st.layout("SearchOn.TFrame", [("SearchOn.surface", {"sticky": "nswe"})])
    for name, normal, fg, hot, edge in [
        ("", SOFT, TEXT, "#d8eee8", SOFT),
        ("Accent.", ACCENT, CARD, HOVER, ACCENT),
        ("Danger.", "#fff1f4", "#b22e49", "#ffdae3", "#ffdce5"),
        ("Secondary.", CARD, TEXT, "#e3f3ef", LINE),
        ("Ghost.", CARD, ACCENT, "#e2f5ee", CARD),
    ]:
        key = (name or "Soft.") + "face"
        tile(
            key,
            normal,
            edge,
            CARD,
            disabled=("#f1f5f3", "#e8f0ed"),
            pressed=(hot, hot),
            active=(hot, hot),
            focus=(normal, "#3aa98f"),
        )
        style = name + "TButton"
        st.layout(
            style,
            [
                (
                    key,
                    {
                        "sticky": "nswe",
                        "children": [
                            (
                                "Button.padding",
                                {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]},
                            )
                        ],
                    },
                )
            ],
        )
        st.configure(
            style,
            padding=(15, 8),
            width=0,
            anchor="center",
            borderwidth=0,
            foreground=fg,
            font=(FONT, 10, "bold" if name == "Accent." else "normal"),
        )
        st.map(style, foreground=[("disabled", "#8ba09c"), ("!disabled", fg)])
    for name in ("TCombobox", "TEntry"):
        st.configure(
            name,
            padding=(7, 6),
            fieldbackground=CARD,
            bordercolor=LINE,
            lightcolor=CARD,
            darkcolor=CARD,
            arrowcolor=MUTED,
        )
        st.map(
            name,
            fieldbackground=[("readonly", CARD)],
            bordercolor=[("focus", ACCENT)],
            selectforeground=[("readonly", TEXT)],
            selectbackground=[("readonly", CARD)],
        )
    line = tkfont.Font(root=root, family=FONT, size=10).metrics("linespace")
    st.configure(
        "Treeview",
        rowheight=max(38, line + 19),
        background=CARD,
        fieldbackground=CARD,
        foreground=TEXT,
        borderwidth=0,
    )
    st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    st.map("Treeview", background=[("selected", "#d9f3ea")], foreground=[("selected", "#064f43")])
    st.configure(
        "Treeview.Heading",
        background="#f0f6f4",
        foreground="#496a64",
        padding=(4, 9),
        relief="flat",
        borderwidth=0,
        font=(FONT, 9, "bold"),
    )
    st.map("Treeview.Heading", background=[("active", "#def1ea")])
    st.configure(
        "TScrollbar",
        background="#b8d1ca",
        troughcolor="#f2f7f5",
        bordercolor="#f2f7f5",
        lightcolor="#b8d1ca",
        darkcolor="#b8d1ca",
        arrowcolor="#658681",
        borderwidth=0,
        arrowsize=11,
    )
    size = min(26, max(18, round(root.winfo_fpixels("14p"))))
    for key, name, outer, selected, fg in [
        ("Approver", "TCheckbutton", CARD, ACCENT, TEXT),
        ("Auto", "Header.TCheckbutton", BG, ACCENT, TEXT),
        ("Debug", "Debug.TCheckbutton", BG, "#c87213", TEXT),
        ("Bell", "Bell.TCheckbutton", NAVY, "#0e9579", "#dbf4eb"),
    ]:
        if key in {"Auto", "Debug"}:
            off = _switch(root, size, False, selected)
            on = _switch(root, size, True, selected)
        else:
            off = _tile(root, outer, "#87a59e", outer, 5, size, size)
            on = _tile(root, selected, selected, outer, 5, size, size, True)
        st.element_create(key + ".indicator", "image", off, ("selected", on), sticky="w")
        st.layout(
            name,
            [
                (
                    "Checkbutton.padding",
                    {
                        "sticky": "nswe",
                        "children": [
                            (key + ".indicator", {"side": "left"}),
                            (
                                "Checkbutton.focus",
                                {"side": "left", "children": [("Checkbutton.label", {"sticky": "nswe"})]},
                            ),
                        ],
                    },
                )
            ],
        )
        st.configure(name, background=outer, foreground=fg, padding=(3, 5))
        st.map(
            name,
            background=[("active", outer)],
            foreground=[("selected", selected if outer != NAVY else "white"), ("!selected", fg)],
        )


class NavItem(tk.Canvas):
    """A keyboard-focusable rail destination with a compact layout."""

    def __init__(self, parent, glyph, label, short, command):
        self.label, self.short, self.glyph = label, short, glyph
        self.command = command
        self.selected = self.hover = self.compact = False
        self.count = None
        super().__init__(
            parent,
            width=1,
            height=48,
            background=NAVY,
            highlightthickness=0,
            cursor="hand2",
            takefocus=True,
            bd=0,
        )
        self.pack(fill="x", padx=10, pady=3)
        self.bind("<Configure>", self.paint)
        self.bind("<FocusIn>", self.paint)
        self.bind("<FocusOut>", self.paint)
        self.bind("<Enter>", lambda e: self._over(True))
        self.bind("<Leave>", lambda e: self._over(False))
        self.bind("<ButtonRelease-1>", self._click)
        for key in ("<Return>", "<space>"):
            self.bind(key, lambda e: self.command())

    def _over(self, value):
        self.hover = value
        self.paint()

    def _click(self, event):
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.focus_set()
            self.command()

    def paint(self, _event=None):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        fg = "white" if self.selected or self.hover else "#b3d2c9"
        fill = ACCENT if self.selected else "#174640" if self.hover else NAVY

        def capsule(x, y, r, b, rounding, color, edge=""):
            d = rounding
            self.create_polygon(
                x + d,
                y,
                r - d,
                y,
                r,
                y,
                r,
                y + d,
                r,
                b - d,
                r,
                b,
                r - d,
                b,
                x + d,
                b,
                x,
                b,
                x,
                b - d,
                x,
                y + d,
                x,
                y,
                smooth=True,
                splinesteps=20,
                fill=color,
                outline=edge,
            )

        capsule(
            1, 1, w - 1, h - 1, 11, fill, "#52d1be" if self.focus_get() == self and not self.selected else ""
        )
        if self.compact:
            size = min(round(self.winfo_fpixels("12p")), round(h * 0.43))
            self.create_text(w / 2, h * .31, text=self.glyph, font=(SYMBOL, -size), fill=fg)
            self.create_text(w / 2, h * .74, text=self.short, font=(FONT, -round(size * .68)), fill=fg)
        else:
            self.create_text(24, h / 2, text=self.glyph, font=(SYMBOL, 13), fill=fg)
            self.create_text(45, h / 2, text=self.label, font=(FONT, 10, "bold"), fill=fg, anchor="w")
            if self.count is not None:
                capsule(w - 44, h / 2 - 11, w - 10, h / 2 + 11, 10, "#22947c" if self.selected else "#21514a")
                self.create_text(
                    w - 27,
                    h / 2,
                    text=str(self.count) if self.count < 100 else "99+",
                    font=("Segoe UI", 9, "bold"),
                    fill="white",
                )
