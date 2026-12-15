"""Selection controls shared by the two history tables."""

from tkinter import ttk


class SelectionActions(ttk.Frame):
    """Select only current rows. Always snapshot the selection before confirmation."""

    def __init__(self, parent, tree, rows, remove, eligible=lambda row: True):
        super().__init__(parent)
        self.tree = tree
        self.rows = rows
        self.remove = remove
        self.eligible = eligible
        self.select = ttk.Button(self, text="全选", style="Secondary.TButton", command=self.toggle)
        self.select.pack(side="left")
        self.delete = ttk.Button(self, text="删除所选", style="Danger.TButton", command=self.delete_selected)
        self.delete.pack(side="left", padx=(7, 0))
        tree.bind("<Control-a>", self.select_all)
        tree.bind("<Delete>", self.delete_selected)
        self.sync()

    def selection(self):
        rows = self.rows()
        return [rows[key] for key in self.tree.selection() if key in rows]

    def sync(self, _event=None):
        rows = self.rows()
        selected = self.selection()
        all_selected = bool(rows) and len(selected) == len(rows)
        self.select.configure(text="取消全选" if all_selected else "全选")
        self.select.state(["!disabled"] if rows else ["disabled"])
        count = sum(1 for row in selected if self.eligible(row))
        self.delete.configure(text=f"删除所选 ({count})" if count else "删除所选")
        self.delete.state(["!disabled"] if count else ["disabled"])

    def select_all(self, _event=None):
        items = self.tree.get_children()
        if items:
            self.tree.selection_set(*items)
            if self.tree.focus() not in items:
                self.tree.focus(items[0])
            self.tree.focus_set()
        self.sync()
        return "break"

    def toggle(self):
        selected = self.tree.selection()
        if selected and len(selected) == len(self.rows()):
            self.tree.selection_remove(*selected)
            self.tree.focus_set()
            self.sync()
        else:
            self.select_all()

    def delete_selected(self, _event=None):
        rows = self.selection()
        if any(self.eligible(row) for row in rows):
            self.remove(rows)
        return "break"
